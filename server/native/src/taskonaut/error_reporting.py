"""Best-effort internal API errors sent to an explicitly configured Sentry origin."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import ssl
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from dns.asyncresolver import Resolver
from dns.exception import DNSException, Timeout as DNSTimeout
from opentelemetry import trace

from .structured_logging import log_event, request_id

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ORIGIN = re.compile(
    rf"(?P<scheme>https?)://(?P<host>{_DNS_LABEL}(?:\.{_DNS_LABEL})*)"
    rf"(?::(?P<port>[1-9][0-9]{{0,4}}))?"
)
_MAX_DSN_BYTES = 2048
_QUEUE_CAPACITY = 16
_DELIVERY_SECONDS = 2.0
_SEND_INTERVAL = 1.0

type DeliveryOutcome = Literal[
    "no_correlation", "queue_full", "shutdown", "timeout", "transport_error",
    "invalid_response", "rate_limited", "receiver_error", "receiver_2xx",
]


def _record_outcome(outcome: DeliveryOutcome, count: int = 1) -> None:
    # These are delivery receipts, not additional product incidents. A 2xx
    # only acknowledges the HTTP request; it says nothing about issue storage.
    log_event("error_report.delivery", "error report delivery outcome", outcome=outcome, count=count)


@dataclass(frozen=True)
class ApiErrorReporting:
    origin: str
    dsn_file: Path
    release: str
    environment: str
    service: str


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


@dataclass(frozen=True)
class _TraceContext:
    trace_id: str
    span_id: str
    request_id: str = ""


def _active_trace() -> _TraceContext | None:
    """Capture the native span before the delivery task leaves its context."""
    try:
        context = trace.get_current_span().get_span_context()
    except Exception:  # noqa: BLE001 - an untraced report is dropped, not invented
        return None
    if not context.is_valid:
        return None
    return _TraceContext(format(context.trace_id, "032x"), format(context.span_id, "016x"))


def _read_dsn(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return ""
        raw = file.read(_MAX_DSN_BYTES + 1)
    return raw.decode("ascii").rstrip("\r\n") if len(raw) <= _MAX_DSN_BYTES else ""


class ApiErrorReporter:
    def __init__(
        self, scheme: str, host: str, port: int, project: str, key: str, *,
        release: str, environment: str, service: str,
    ):
        self._scheme = scheme
        self._host = host
        self._port = port
        self._project = project
        self._key = key
        self._release = release
        self._environment = environment
        self._service = service
        self._tls = ssl.create_default_context() if scheme == "https" else None
        self._queue: asyncio.Queue[_TraceContext] = asyncio.Queue(_QUEUE_CAPACITY)

    @classmethod
    def from_settings(cls, settings: ApiErrorReporting) -> ApiErrorReporter | None:
        origin = _ORIGIN.fullmatch(settings.origin)
        if origin is None:
            return None

        scheme = origin["scheme"]
        port = int(origin["port"] or _default_port(scheme))
        if not 1 <= port <= 65535:
            return None

        host = origin["host"]
        try:
            dsn = _read_dsn(settings.dsn_file)
        except (OSError, UnicodeError, ValueError):
            return None
        match = re.fullmatch(
            rf"(?P<scheme>https?)://(?P<key>[A-Za-z0-9_-]{{1,128}})@{re.escape(host)}"
            rf"(?::(?P<port>[1-9][0-9]{{0,4}}))?/(?P<project>[1-9][0-9]{{0,19}})",
            dsn,
        )
        if match is None or match["scheme"] != scheme:
            return None
        dsn_port = int(match["port"] or _default_port(match["scheme"]))
        if not 1 <= dsn_port <= 65535 or dsn_port != port:
            return None
        try:
            return cls(
                scheme, host, port, match["project"], match["key"],
                release=settings.release, environment=settings.environment, service=settings.service,
            )
        except OSError:
            return None

    def record(self) -> None:
        context = _active_trace()
        if context is None:
            local_id = request_id.get()
            if not local_id:
                _record_outcome("no_correlation")
                return
            context = _TraceContext("", "", local_id)
        try:
            self._queue.put_nowait(context)
        except asyncio.QueueFull:
            _record_outcome("queue_full")

    async def run(self) -> None:
        interrupted = 0
        try:
            while True:
                context = await self._queue.get()
                try:
                    outcome = await asyncio.wait_for(self._send(context), timeout=_DELIVERY_SECONDS)
                except asyncio.CancelledError:
                    interrupted = 1
                    raise
                except (TimeoutError, DNSTimeout):
                    outcome = "timeout"
                except (DNSException, OSError):
                    outcome = "transport_error"
                finally:
                    self._queue.task_done()
                _record_outcome(outcome)
                await asyncio.sleep(_SEND_INTERVAL)
        except asyncio.CancelledError:
            pending = self._queue.qsize()
            for _ in range(pending):
                self._queue.get_nowait()
                self._queue.task_done()
            if interrupted + pending:
                _record_outcome("shutdown", interrupted + pending)
            raise

    async def _send(self, context: _TraceContext) -> DeliveryOutcome:
        event_id = uuid4().hex
        correlation = (
            {"tags": {"service": self._service, "trace_id": context.trace_id},
             "contexts": {"trace": {"trace_id": context.trace_id, "span_id": context.span_id}}}
            if context.trace_id else
            {"tags": {"service": self._service, "request_id": context.request_id}}
        )
        body = b"\n".join((
            json.dumps({"event_id": event_id}).encode("ascii"),
            b'{"type":"event"}',
            json.dumps({
                "event_id": event_id,
                "level": "error",
                "platform": "python",
                "message": "internal",
                "release": self._release,
                "environment": self._environment,
                **correlation,
            }).encode("ascii"),
            b"",
        ))
        # Send one fixed HTTP request through the sidecar. Only its response
        # status prefix is parsed; receiver text never enters telemetry.
        authority = (
            self._host if self._port == _default_port(self._scheme)
            else f"{self._host}:{self._port}"
        )
        head = (
            f"POST /api/{self._project}/envelope/ HTTP/1.1\r\n"
            f"Host: {authority}\r\n"
            "Content-Type: application/x-sentry-envelope\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"X-Sentry-Auth: Sentry sentry_version=7, sentry_key={self._key}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        # Respect the Pod's DNS search list for short .svc names without
        # delegating cancellable work to the API's default executor.
        addresses = await Resolver().resolve_name(self._host, search=True, lifetime=_DELIVERY_SECONDS)
        for address, family in addresses.addresses_and_families():
            try:
                reader, writer = await asyncio.open_connection(
                    address, self._port, family=family, flags=socket.AI_NUMERICHOST, limit=1024,
                    **({"ssl": self._tls, "server_hostname": self._host} if self._tls else {}),
                )
                break
            except OSError:
                continue
        else:
            return "transport_error"
        try:
            writer.write(head + body)
            await writer.drain()
            try:
                prefix = await reader.readexactly(13)
            except asyncio.IncompleteReadError:
                return "invalid_response"
            if re.fullmatch(rb"HTTP/1\.[01] [1-5][0-9]{2} ", prefix) is None:
                return "invalid_response"
            status = prefix[9:12]
            if status.startswith(b"2"):
                return "receiver_2xx"
            if status == b"429":
                return "rate_limited"
            return "receiver_error"
        finally:
            writer.transport.abort()
