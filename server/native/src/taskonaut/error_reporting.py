"""Best-effort internal API errors sent to an explicitly configured mesh origin."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from dns.asyncresolver import Resolver
from dns.exception import DNSException
from opentelemetry import trace

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_MESH_ORIGIN = re.compile(
    rf"http://(?P<host>{_DNS_LABEL}\.{_DNS_LABEL}\.svc(?:\.cluster\.local)?):(?P<port>[1-9][0-9]{{0,4}})"
)
_MAX_DSN_BYTES = 2048
_QUEUE_CAPACITY = 16
_DELIVERY_SECONDS = 2.0
_SEND_INTERVAL = 1.0


@dataclass(frozen=True)
class ApiErrorReporting:
    mesh_origin: str
    dsn_file: Path
    release: str
    environment: str
    service: str


@dataclass(frozen=True)
class _TraceContext:
    trace_id: str
    span_id: str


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
        self, host: str, port: int, project: str, key: str, *,
        release: str, environment: str, service: str,
    ):
        self._host = host
        self._port = port
        self._project = project
        self._key = key
        self._release = release
        self._environment = environment
        self._service = service
        self._queue: asyncio.Queue[_TraceContext] = asyncio.Queue(_QUEUE_CAPACITY)

    @classmethod
    def from_settings(cls, settings: ApiErrorReporting) -> ApiErrorReporter | None:
        origin = _MESH_ORIGIN.fullmatch(settings.mesh_origin)
        if origin is None or not 1 <= (port := int(origin["port"])) <= 65535:
            return None

        host = origin["host"]
        try:
            dsn = _read_dsn(settings.dsn_file)
        except (OSError, UnicodeError, ValueError):
            return None
        match = re.fullmatch(rf"http://([A-Za-z0-9_-]{{1,128}})@{re.escape(host)}:{port}/([1-9][0-9]{{0,19}})", dsn)
        if match is None:
            return None
        return cls(
            host, port, match[2], match[1],
            release=settings.release, environment=settings.environment, service=settings.service,
        )

    def record(self) -> None:
        context = _active_trace()
        if context is None:
            return
        try:
            self._queue.put_nowait(context)
        except asyncio.QueueFull:
            pass

    async def run(self) -> None:
        while True:
            context = await self._queue.get()
            try:
                await asyncio.wait_for(self._send(context), timeout=_DELIVERY_SECONDS)
            except (DNSException, OSError, TimeoutError):
                pass
            finally:
                self._queue.task_done()
            await asyncio.sleep(_SEND_INTERVAL)

    async def _send(self, context: _TraceContext) -> None:
        event_id = uuid4().hex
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
                "tags": {"service": self._service, "trace_id": context.trace_id},
                "contexts": {"trace": {
                    "trace_id": context.trace_id, "span_id": context.span_id,
                }},
            }).encode("ascii"),
            b"",
        ))
        # Send one fixed HTTP request through the sidecar. Remote headers, reason
        # phrases and bodies never reach an HTTP client's diagnostics.
        head = (
            f"POST /api/{self._project}/envelope/ HTTP/1.1\r\n"
            f"Host: {self._host}:{self._port}\r\n"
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
                )
                break
            except OSError:
                continue
        else:
            return
        try:
            writer.write(head + body)
            await writer.drain()
            await reader.read(1)
        finally:
            writer.transport.abort()
