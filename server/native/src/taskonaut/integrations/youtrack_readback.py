"""Bounded GET-only retries for YouTrack transport read-backs."""

import asyncio
import http.client
import math
import time
import urllib.error
from typing import Any

import httpx
from app.connector_errors import retry_after_seconds

TRANSIENT_HTTP_STATUSES = {
    408: "timeout",
    429: "rate_limit",
    500: "server_error",
    502: "server_error",
    503: "server_error",
    504: "server_error",
}
GET_RETRY_DELAYS = (0.5, 1.5)
GET_RETRY_MAX_ATTEMPTS = len(GET_RETRY_DELAYS) + 1
GET_RETRY_MAX_TOTAL_SLEEP = 5.0
RAW_TRANSPORT_ERRORS = (
    TimeoutError,
    ConnectionError,
    urllib.error.URLError,
    http.client.HTTPException,
    httpx.TransportError,
)


def valid_http_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def error_retry_after(error: Exception) -> int | None:
    raw = getattr(error, "retry_after", None)
    if type(raw) is int and raw >= 0:
        return min(raw, 86401)
    if isinstance(raw, float) and math.isfinite(raw) and raw >= 0:
        return min(math.ceil(raw), 86401)
    if isinstance(raw, str):
        return retry_after_seconds(raw)
    headers = getattr(error, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        value = headers.get("Retry-After")
        if isinstance(value, str):
            return retry_after_seconds(value)
    return None


def transport_failure(error: Exception, transport: Any) -> tuple[int | None, str | None, int | None] | None:
    """Classify provider transport failures into (status_code, transient_category, retry_after)."""
    if isinstance(error, transport.TrackerError):
        status = valid_http_status(getattr(error, "http_status", None))
        retry_after = error_retry_after(error)
        if status is not None:
            return status, TRANSIENT_HTTP_STATUSES.get(status), retry_after
        message = str(error)
        if message.endswith(": deadline exceeded"):
            return None, "timeout", retry_after
        if message.endswith(": transport failed"):
            return None, "network", retry_after
        return None, None, retry_after
    if isinstance(error, urllib.error.HTTPError):
        status = valid_http_status(getattr(error, "code", None))
        return (
            status,
            TRANSIENT_HTTP_STATUSES.get(status) if status is not None else None,
            error_retry_after(error),
        )
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return None, "timeout", None
    if isinstance(error, urllib.error.URLError):
        category = "timeout" if isinstance(error.reason, TimeoutError) else "network"
        return None, category, None
    if isinstance(error, (ConnectionError, http.client.HTTPException, httpx.TransportError)):
        return None, "network", None
    return None


def checked_transport(
    request,
    effect: Any,
    loop: asyncio.AbstractEventLoop,
    transport: Any,
    *,
    allow_get_retry,
    sleep=None,
):
    sleeper = time.sleep if sleep is None else sleep

    def checked(method, url, params=None, body=None):
        attempts = GET_RETRY_MAX_ATTEMPTS if method == "GET" and allow_get_retry() else 1
        slept = 0.0
        for attempt in range(attempts):
            asyncio.run_coroutine_threadsafe(effect.authorize(), loop).result()
            try:
                return request(method, url, params, body)
            except Exception as error:
                if method != "GET" or attempt + 1 >= attempts:
                    raise
                details = transport_failure(error, transport)
                if details is None or details[1] is None:
                    raise
                retry_after = details[2]
                base_delay = GET_RETRY_DELAYS[attempt]
                delay = max(base_delay, float(retry_after)) if retry_after is not None else base_delay
                if slept + delay > GET_RETRY_MAX_TOTAL_SLEEP:
                    raise
                sleeper(delay)
                slept += delay

    return checked
