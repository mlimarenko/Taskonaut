"""Bounded same-origin RUM beacon ingest.

The browser batches Web Vitals, JavaScript errors and failed API observations
and posts them here with ``navigator.sendBeacon``. Nothing is persisted: each
accepted record becomes one ``rum.*`` log event through the shared formatter.
The endpoint stays out of the generated OpenAPI client because only the
browser beacon calls it. Unknown fields are ignored and the body is capped
before parsing.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response

from .structured_logging import log_event

MAX_BODY_BYTES = 16 * 1024
MAX_EVENTS = 50
VITAL_METRICS = frozenset({"LCP", "CLS", "INP", "TTFB", "FCP"})
VITAL_RATINGS = frozenset({"good", "needs-improvement", "poor"})
ERROR_SOURCES = frozenset({"js", "api"})
CONSENT_STATES = frozenset({"granted", "denied"})
ERROR_TYPES = frozenset({"error", "rejection", "http", "network"})


def _route(value: Any) -> str:
    return value if isinstance(value, str) and value in {"/", "/api"} else "unmatched"


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _integer(value: Any, *, maximum: int = 2**31 - 1) -> int | None:
    number = _number(value)
    if isinstance(number, float) and not number.is_integer():
        return None
    if number is None or not 0 <= int(number) <= maximum:
        return None
    return int(number)


def _emit(event: dict[str, Any]) -> None:
    kind = event.get("type")
    route = _route(event.get("route"))
    if kind == "vital":
        metric = event.get("metric")
        value = _number(event.get("value"))
        rating = event.get("rating")
        if (not isinstance(metric, str) or metric not in VITAL_METRICS or value is None
                or not isinstance(rating, str) or rating not in VITAL_RATINGS):
            return
        log_event("rum.vital", f"{metric} {rating}", metric=metric, value=value,
                  rating=rating, route=route)
    elif kind == "error":
        source = event.get("source")
        error_type = event.get("error_type")
        if not isinstance(error_type, str) or error_type not in ERROR_TYPES:
            error_type = "error"
        status = _integer(event.get("status"), maximum=599)
        if not isinstance(source, str) or source not in ERROR_SOURCES:
            return
        duration = _number(event.get("duration_ms"))
        log_event(
            "rum.error", f"{source} {error_type}", source=source, error_type=error_type,
            route=route,
            status=status or 0, duration_ms=duration,
        )
    elif kind == "consent":
        state = event.get("state")
        if isinstance(state, str) and state in CONSENT_STATES:
            log_event("rum.consent", f"consent {state}", state=state)
    # Unknown event types and fields are ignored deliberately.


def same_origin(request: Request, origin: str | None, public_url: str = "") -> bool:
    """The beacon's only cross-site check, against the configured public origin.

    TLS terminates at the ingress, so ``request.url`` carries the internal scheme
    and port; comparing it with a browser Origin rejects every real beacon. An
    absent Origin stays same-site because sendBeacon may omit it.
    """
    if not origin:
        return True
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    expected = urlsplit(public_url) if public_url else None
    if expected is not None and expected.hostname:
        return parsed.scheme == expected.scheme and parsed.netloc == expected.netloc
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    if not host:
        return False
    forwarded = urlsplit(f"//{host}")
    return parsed.hostname == forwarded.hostname


def routes(public_url: str = "") -> APIRouter:
    router = APIRouter()

    @router.post("/api/telemetry/rum", include_in_schema=False, status_code=204)
    async def ingest(request: Request) -> Response:
        if not same_origin(request, request.headers.get("origin"), public_url):
            return Response(status_code=403)
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            return Response(status_code=403)
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > MAX_BODY_BYTES:
                    return Response(status_code=413)
            except ValueError:
                return Response(status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                return Response(status_code=413)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return Response(status_code=400)
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list) or len(events) > MAX_EVENTS:
            return Response(status_code=400)
        for event in events:
            if isinstance(event, dict):
                _emit(event)
        return Response(status_code=204)

    return router
