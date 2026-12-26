"""One content-free trace across HTTP, application logs and the export target."""

import asyncio
import io
import json
import logging
import os
import socket
import unittest
import uuid
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from dns.asyncresolver import Resolver
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.requests import ClientDisconnect, Request
from temporalio.client import SignalWorkflowInput
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from taskonaut import structured_logging
from taskonaut.api import COOKIE, create_app
from taskonaut.error_reporting import ApiErrorReporter, ApiErrorReporting
from taskonaut.lens_config import validate_lens_pair
from taskonaut.models import Base, Session, User
from taskonaut.postgres import create_engine
from taskonaut.product_routes import ProductReadService, Reader
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings
from taskonaut.structured_logging import configure_logging
from taskonaut.telemetry import (
    DB_ATTRIBUTES,
    CorrelationTracing,
    RequestTracing,
    SafeTracer,
    database_phase,
    history_phase,
)

INBOUND = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
INBOUND_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
INBOUND_SPAN = "00f067aa0ba902b7"


REPORT_METADATA = {"release": "a" * 40, "environment": "dev", "service": "taskonaut"}


def span_context(trace_id=INBOUND_TRACE, span_id=INBOUND_SPAN):
    return trace.SpanContext(
        trace_id=int(trace_id, 16), span_id=int(span_id, 16),
        is_remote=False, trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED),
    )


def recording_tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return SafeTracer(provider.get_tracer("test")), exporter


def traced_app(
    tracer: SafeTracer, *, role: str = "api", raise_app_exceptions: bool = True, report_internal_error=None,
) -> httpx.AsyncClient:
    app = FastAPI()

    @app.get("/api/items/{item_id}")
    async def item(item_id: str):
        if item_id == "boom":
            raise RuntimeError("The synthetic request failed with private content.")
        return {"id": item_id}

    @app.get("/api/unavailable")
    async def unavailable():
        return JSONResponse(status_code=503, content={"detail": "Synthetic unavailable."})

    @app.get("/api/missing")
    async def missing():
        return JSONResponse(status_code=404, content={"detail": "Synthetic missing."})

    @app.get("/api/internal")
    async def internal():
        return JSONResponse(status_code=500, content={"detail": "Private marker."})

    app.add_middleware(RequestTracing, owned_tracer=tracer, role=role, report_internal_error=report_internal_error)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
        base_url="http://synthetic",
    )


class RequestRecordTests(unittest.IsolatedAsyncioTestCase):
    """One access record per request; a failed request adds one exception record."""

    def setUp(self) -> None:
        self.stream = io.StringIO()
        configure_logging(stream=self.stream, force=True)

    def tearDown(self) -> None:
        configure_logging(stream=io.StringIO(), force=True)
        logging.getLogger().handlers.clear()
        structured_logging._CONFIGURED = False

    def records(self, event: str) -> list[dict]:
        payloads = [json.loads(line) for line in self.stream.getvalue().splitlines() if line]
        return [payload for payload in payloads if payload["event"] == event]

    async def test_request_emits_one_access_record_with_its_contract_fields(self):
        tracer, exporter = recording_tracer()
        async with traced_app(tracer) as client:
            response = await client.get("/api/items/42", headers={"traceparent": INBOUND})
        self.assertEqual(response.status_code, 200)
        [access] = self.records("http.request")
        self.assertEqual(access["method"], "GET")
        self.assertEqual(access["route"], "/api/items/{item_id}")
        self.assertEqual(access["status"], 200)
        self.assertEqual(access["role"], "api")
        self.assertIsInstance(access["duration_ms"], float)
        self.assertGreaterEqual(access["duration_ms"], 0)
        self.assertEqual(self.records("exception"), [])
        [span] = exporter.get_finished_spans()
        self.assertEqual(span.name, "taskonaut.http.request")
        self.assertEqual(format(span.context.trace_id, "032x"), INBOUND_TRACE)
        self.assertEqual(access["trace_id"], INBOUND_TRACE)
        self.assertEqual(access["span_id"], format(span.context.span_id, "016x"))
        self.assertNotIn("/api/items/42", json.dumps(access))

    async def test_handled_server_error_adds_one_exception_record(self):
        tracer, _ = recording_tracer()
        async with traced_app(tracer) as client:
            response = await client.get("/api/unavailable")
        self.assertEqual(response.status_code, 503)
        [access] = self.records("http.request")
        self.assertEqual((access["method"], access["route"], access["status"]), ("GET", "/api/unavailable", 503))
        [failure] = self.records("exception")
        self.assertTrue(failure["handled"])
        self.assertEqual((failure["method"], failure["route"], failure["status"]), ("GET", "/api/unavailable", 503))
        self.assertEqual(failure["exception_type"], "HTTPException")

    async def test_raised_exception_adds_one_unhandled_record(self):
        tracer, _ = recording_tracer()
        report = Mock()
        async with traced_app(tracer, report_internal_error=report) as client:
            with self.assertRaises(RuntimeError):
                await client.get("/api/items/boom")
        report.assert_called_once_with()
        [access] = self.records("http.request")
        self.assertEqual((access["method"], access["route"], access["outcome"]), ("GET", "/api/items/{item_id}", "error"))
        self.assertNotIn("status", access)
        [failure] = self.records("exception")
        self.assertFalse(failure["handled"])
        self.assertEqual(failure["exception_type"], "RuntimeError")
        self.assertEqual(failure["route"], "/api/items/{item_id}")
        self.assertRegex(failure["fingerprint"], r"^[0-9a-f]{16}$")
        self.assertNotIn("exception_message", failure)
        self.assertNotIn("stack", failure)

    async def test_only_internal_500_reports_once_without_request_or_error_data(self):
        tracer, _ = recording_tracer()
        report = Mock()
        async with traced_app(tracer, raise_app_exceptions=False, report_internal_error=report) as client:
            for path, status in (("/api/missing", 404), ("/api/unavailable", 503), ("/api/items/42", 200)):
                self.assertEqual((await client.get(path)).status_code, status)
            report.assert_not_called()
            response = await client.get("/api/internal?private=query")
            self.assertEqual((response.status_code, response.json()), (500, {"detail": "Private marker."}))
            report.assert_called_once_with()

    async def test_cancellation_and_exception_after_response_start_do_not_report(self):
        tracer, _ = recording_tracer()
        report = Mock()
        send = AsyncMock()
        scope = {"type": "http", "method": "GET"}

        async def cancelled(_scope, _receive, _send):
            raise asyncio.CancelledError

        async def failed_after_start(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 500})
            raise RuntimeError("Private stream failure.")

        for app, error in ((cancelled, asyncio.CancelledError), (failed_after_start, RuntimeError)):
            with self.assertRaises(error):
                await RequestTracing(app, tracer, report_internal_error=report)(scope, None, send)
        report.assert_not_called()

    async def test_real_request_stream_disconnect_propagates_without_reporting(self):
        tracer, exporter = recording_tracer()
        report = Mock()
        receive = AsyncMock(return_value={"type": "http.disconnect"})
        send = AsyncMock()

        async def upload(scope, receive, _send):
            await Request(scope, receive).body()

        with self.assertRaises(ClientDisconnect):
            await RequestTracing(upload, tracer, report_internal_error=report)(
                {"type": "http", "method": "POST"}, receive, send,
            )
        send.assert_not_awaited()
        report.assert_not_called()
        self.assertEqual(self.records("exception"), [])
        [access] = self.records("http.request")
        self.assertEqual(access["outcome"], "disconnected")
        self.assertNotIn("status", access)
        [span] = exporter.get_finished_spans()
        self.assertEqual(span.attributes["taskonaut.http.outcome"], "disconnected")
        self.assertEqual(span.status.status_code, trace.StatusCode.UNSET)
        self.assertEqual(access["trace_id"], format(span.context.trace_id, "032x"))

    async def test_disconnect_after_response_start_preserves_status(self):
        tracer, exporter = recording_tracer()
        report = Mock()

        async def disconnected(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 201})
            raise ClientDisconnect

        with self.assertRaises(ClientDisconnect):
            await RequestTracing(disconnected, tracer, report_internal_error=report)(
                {"type": "http", "method": "POST"}, None, AsyncMock(),
            )
        report.assert_not_called()
        self.assertEqual(self.records("exception"), [])
        [access] = self.records("http.request")
        self.assertEqual((access["outcome"], access["status"]), ("disconnected", 201))
        [span] = exporter.get_finished_spans()
        self.assertEqual(span.attributes["taskonaut.http.outcome"], "disconnected")
        self.assertEqual(span.status.status_code, trace.StatusCode.UNSET)

    async def test_cancellation_records_actual_status_only_when_started(self):
        for status in (None, 202, 503):
            with self.subTest(status=status):
                self.stream.seek(0)
                self.stream.truncate()
                tracer, exporter = recording_tracer()
                report = Mock()

                async def cancelled(_scope, _receive, send, response_status=status):
                    if response_status is not None:
                        await send({"type": "http.response.start", "status": response_status})
                    raise asyncio.CancelledError

                with self.assertRaises(asyncio.CancelledError):
                    await RequestTracing(cancelled, tracer, report_internal_error=report)(
                        {"type": "http", "method": "GET"}, None, AsyncMock(),
                    )
                report.assert_not_called()
                self.assertEqual(self.records("exception"), [])
                [access] = self.records("http.request")
                self.assertEqual(access["outcome"], "cancelled")
                if status is None:
                    self.assertNotIn("status", access)
                else:
                    self.assertEqual(access["status"], status)
                [span] = exporter.get_finished_spans()
                self.assertEqual(span.attributes["taskonaut.http.outcome"], "cancelled")
                expected = trace.StatusCode.ERROR if status == 503 else trace.StatusCode.UNSET
                self.assertEqual(span.status.status_code, expected)

    async def test_health_failure_does_not_create_incident(self):
        tracer, exporter = recording_tracer()
        report = Mock()

        async def health(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 503})

        await RequestTracing(health, tracer, report_internal_error=report)(
            {"type": "http", "method": "GET", "path": "/health"}, None, AsyncMock(),
        )
        report.assert_not_called()
        self.assertEqual(self.records("exception"), [])
        [span] = exporter.get_finished_spans()
        self.assertEqual(span.status.status_code, trace.StatusCode.ERROR)

    async def test_health_exception_propagates_without_incident(self):
        tracer, exporter = recording_tracer()
        report = Mock()

        async def health(_scope, _receive, _send):
            raise RuntimeError("private")

        with self.assertRaises(RuntimeError):
            await RequestTracing(health, tracer, report_internal_error=report)(
                {"type": "http", "method": "GET", "path": "/health"}, None, AsyncMock(),
            )
        report.assert_not_called()
        self.assertEqual(self.records("exception"), [])
        [access] = self.records("http.request")
        self.assertEqual(access["outcome"], "error")
        self.assertNotIn("status", access)
        [span] = exporter.get_finished_spans()
        self.assertEqual(span.status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(span.attributes["taskonaut.error.type"], "RuntimeError")


class ApiErrorReporterTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_destination_and_fixed_envelope(self):
        host = "receiver.fixture.svc"
        origin = f"http://{host}:8000"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dsn"
            for candidate in (
                "http://fixture@other.fixture.svc:8000/42",
                f"http://fixture@{host}:8001/42",
                f"http://fixture@{host}:8000/42?extra=1",
                f"http://fixture@{host}:8000/42/../7",
            ):
                path.write_text(candidate, encoding="ascii")
                self.assertIsNone(ApiErrorReporter.from_settings(ApiErrorReporting(origin, path, **REPORT_METADATA)))
            path.write_text(f"http://fixture@{host}:8000/42\n", encoding="ascii")
            self.assertIsNone(ApiErrorReporter.from_settings(
                ApiErrorReporting("http://receiver.example.org:8000", path, **REPORT_METADATA),
            ))
            reporter = ApiErrorReporter.from_settings(ApiErrorReporting(origin, path, **REPORT_METADATA))

        assert reporter is not None
        with trace.use_span(trace.NonRecordingSpan(span_context())):
            reporter.record()
        report = reporter._queue.get_nowait()
        reader = AsyncMock()
        reader.readexactly.return_value = b"HTTP/1.1 200 "
        writer = Mock()
        writer.drain = AsyncMock()
        answers = Mock()
        answers.addresses_and_families.return_value = (("192.0.2.1", socket.AF_INET),)
        resolver = Mock(resolve_name=AsyncMock(return_value=answers))
        with (
            patch("taskonaut.error_reporting.Resolver", return_value=resolver),
            patch("taskonaut.error_reporting.asyncio.open_connection", return_value=(reader, writer)) as connect,
        ):
            self.assertEqual(await reporter._send(report), "receiver_2xx")
        resolver.resolve_name.assert_awaited_once_with(host, search=True, lifetime=2.0)
        connect.assert_awaited_once_with("192.0.2.1", 8000, family=socket.AF_INET, flags=socket.AI_NUMERICHOST, limit=1024)
        reader.readexactly.assert_awaited_once_with(13)
        writer.transport.abort.assert_called_once_with()
        request = writer.write.call_args.args[0]
        headers, body = request.split(b"\r\n\r\n")
        self.assertTrue(headers.startswith(b"POST /api/42/envelope/ HTTP/1.1\r\n"))
        self.assertIn(b"Host: receiver.fixture.svc:8000", headers)
        self.assertIn(b"X-Sentry-Auth: Sentry sentry_version=7, sentry_key=fixture", headers)
        envelope, item, event = map(json.loads, body.splitlines())
        self.assertEqual(item, {"type": "event"})
        self.assertRegex(envelope["event_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(set(event), {
            "event_id", "level", "platform", "message", "release", "environment", "tags", "contexts",
        })
        self.assertEqual(event["release"], REPORT_METADATA["release"])
        self.assertEqual(event["environment"], REPORT_METADATA["environment"])
        self.assertEqual(event["tags"], {"service": REPORT_METADATA["service"], "trace_id": INBOUND_TRACE})
        self.assertEqual(event["contexts"], {"trace": {
            "trace_id": INBOUND_TRACE, "span_id": INBOUND_SPAN,
        }})
        self.assertNotIn("exception", event)
        self.assertNotIn("stack", event)
        self.assertNotIn("request", event)
        self.assertNotIn(b"private", request.lower())

    async def test_public_https_destination_requires_a_matching_origin_and_uses_tls(self):
        host = "glitchtip.example.org"
        origin = f"https://{host}"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dsn"
            for candidate in (
                f"http://fixture@{host}/9",
                f"https://fixture@{host}:8443/9",
                "https://fixture@other.example.org/9",
            ):
                path.write_text(candidate, encoding="ascii")
                self.assertIsNone(ApiErrorReporter.from_settings(
                    ApiErrorReporting(origin, path, **REPORT_METADATA),
                ))
            path.write_text(f"https://fixture@{host}/9\n", encoding="ascii")
            context = Mock()
            with patch("taskonaut.error_reporting.ssl.create_default_context", return_value=context):
                reporter = ApiErrorReporter.from_settings(
                    ApiErrorReporting(origin, path, **REPORT_METADATA),
                )

        assert reporter is not None
        with trace.use_span(trace.NonRecordingSpan(span_context())):
            reporter.record()
        report = reporter._queue.get_nowait()
        reader = AsyncMock()
        reader.readexactly.return_value = b"HTTP/1.1 202 "
        writer = Mock()
        writer.drain = AsyncMock()
        answers = Mock()
        answers.addresses_and_families.return_value = (("192.0.2.1", socket.AF_INET),)
        resolver = Mock(resolve_name=AsyncMock(return_value=answers))
        with (
            patch("taskonaut.error_reporting.Resolver", return_value=resolver),
            patch("taskonaut.error_reporting.asyncio.open_connection", return_value=(reader, writer)) as connect,
        ):
            self.assertEqual(await reporter._send(report), "receiver_2xx")
        connect.assert_awaited_once_with(
            "192.0.2.1", 443, family=socket.AF_INET, flags=socket.AI_NUMERICHOST,
            limit=1024, ssl=context, server_hostname=host,
        )
        request = writer.write.call_args.args[0]
        headers, _ = request.split(b"\r\n\r\n")
        self.assertTrue(headers.startswith(b"POST /api/9/envelope/ HTTP/1.1\r\n"))
        self.assertIn(f"Host: {host}".encode(), headers)

    async def test_record_refuses_publication_without_a_valid_trace(self):
        reporter = ApiErrorReporter(
            "http", "receiver.fixture.svc", 8000, "42", "fixture", **REPORT_METADATA,
        )
        reporter.record()
        self.assertTrue(reporter._queue.empty())
        with trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)):
            reporter.record()
        self.assertTrue(reporter._queue.empty())
        with trace.use_span(trace.NonRecordingSpan(span_context())):
            reporter.record()
        self.assertFalse(reporter._queue.empty())

    async def test_report_delivery_logs_one_terminal_outcome_without_receiver_text(self):
        responses = iter((b"HTTP/1.1 202 ", b"HTTP/1.1 429 ", b"HTTP/1.0 503 ", b"malformed"))

        async def receive(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(int(line.split(b":", 1)[1]) for line in head.splitlines()
                              if line.lower().startswith(b"content-length:"))
                await reader.readexactly(length)
                writer.write(next(responses) + b" private-receiver-text\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(receive, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            answers = Mock()
            answers.addresses_and_families.return_value = (("127.0.0.1", socket.AF_INET),)
            resolver = Mock(resolve_name=AsyncMock(return_value=answers))
            capture = io.StringIO()
            configure_logging(stream=capture, force=True)
            try:
                with (
                    patch("taskonaut.error_reporting.Resolver", return_value=resolver),
                    patch("taskonaut.error_reporting._QUEUE_CAPACITY", 4),
                    patch("taskonaut.error_reporting._SEND_INTERVAL", 0),
                ):
                    reporter = ApiErrorReporter(
                        "http", "receiver.fixture.svc", port, "42", "fixture-key", **REPORT_METADATA,
                    )
                    reporter.record()
                    with trace.use_span(trace.NonRecordingSpan(span_context())):
                        for _ in range(5):
                            reporter.record()
                    worker = asyncio.create_task(reporter.run())
                    try:
                        await asyncio.wait_for(reporter._queue.join(), timeout=2)
                    finally:
                        worker.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await worker
            finally:
                configure_logging(stream=io.StringIO(), force=True)
            logs = capture.getvalue()
            records = [json.loads(line) for line in logs.splitlines()]
            self.assertEqual(
                [(record["outcome"], record["count"]) for record in records
                 if record["event"] == "error_report.delivery"],
                [(item, 1) for item in ("no_correlation", "queue_full", "receiver_2xx",
                                       "rate_limited", "receiver_error", "invalid_response")],
            )
            for value in ("private-receiver-text", "fixture-key", "receiver.fixture.svc"):
                self.assertNotIn(value, logs)

    async def test_shutdown_counts_the_interrupted_send_and_queued_report_once(self):
        reporter = ApiErrorReporter(
            "http", "receiver.fixture.svc", 8000, "42", "fixture", **REPORT_METADATA,
        )
        started = asyncio.Event()

        async def send(_context):
            started.set()
            await asyncio.Future()

        with trace.use_span(trace.NonRecordingSpan(span_context())):
            reporter.record()
            reporter.record()
        with patch.object(reporter, "_send", new=send), patch("taskonaut.error_reporting.log_event") as log:
            worker = asyncio.create_task(reporter.run())
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
            await asyncio.wait_for(reporter._queue.join(), timeout=2)
        log.assert_called_once_with(
            "error_report.delivery", "error report delivery outcome", outcome="shutdown", count=2,
        )

    async def test_internal_error_captures_the_request_span(self):
        tracer, exporter = recording_tracer()
        reporter = ApiErrorReporter(
            "http", "receiver.fixture.svc", 8000, "42", "fixture", **REPORT_METADATA,
        )
        async with traced_app(
            tracer, raise_app_exceptions=False, report_internal_error=reporter.record,
        ) as client:
            response = await client.get("/api/internal?private=query")
        self.assertEqual(response.status_code, 500)
        [span] = exporter.get_finished_spans()
        context = reporter._queue.get_nowait()
        self.assertEqual(context.trace_id, format(span.context.trace_id, "032x"))
        self.assertEqual(context.span_id, format(span.context.span_id, "016x"))

    async def test_untraced_internal_error_uses_local_request_id_once(self):
        stream = io.StringIO()
        configure_logging(stream=stream, force=True)
        reporter = ApiErrorReporter(
            "http", "receiver.fixture.svc", 8000, "42", "fixture", **REPORT_METADATA,
        )
        try:
            async with traced_app(
                SafeTracer(trace.NoOpTracer()), raise_app_exceptions=False,
                report_internal_error=reporter.record,
            ) as client:
                response = await client.get("/api/internal?private=query")
            self.assertEqual(response.status_code, 500)
            records = [json.loads(line) for line in stream.getvalue().splitlines()]
            access = [record for record in records if record["event"] == "http.request"]
            failures = [record for record in records if record["event"] == "exception"]
            self.assertEqual((len(access), len(failures), reporter._queue.qsize()), (1, 1, 1))
            report = reporter._queue.get_nowait()
            self.assertRegex(report.request_id, r"^[0-9a-f]{32}$")
            self.assertEqual(access[0]["request_id"], report.request_id)
            self.assertEqual(failures[0]["request_id"], report.request_id)
            self.assertNotIn("private", json.dumps(records).lower())
        finally:
            configure_logging(stream=io.StringIO(), force=True)

    async def test_dns_timeout_leaves_no_lookup_running_before_next_event(self):
        loop = asyncio.get_running_loop()
        queries = []

        class Blackhole(asyncio.DatagramProtocol):
            def datagram_received(self, _data, address):
                queries.append(address)

        transport, _ = await loop.create_datagram_endpoint(Blackhole, local_addr=("127.0.0.1", 0))
        self.addCleanup(transport.close)
        resolver = Resolver(configure=False)
        resolver.nameservers = ["127.0.0.1"]
        resolver.port = transport.get_extra_info("sockname")[1]
        outcomes = []
        active = False

        async def stalled_resolution(*args, **kwargs):
            nonlocal active
            self.assertFalse(active)
            active = True
            try:
                return await resolver.resolve_name(*args, **kwargs)
            finally:
                active = False
                outcomes.append("finished")

        reporter = ApiErrorReporter(
            "http", "receiver.fixture.svc", 8000, "42", "fixture", **REPORT_METADATA,
        )
        with trace.use_span(trace.NonRecordingSpan(span_context())):
            reporter.record()
            reporter.record()
        resolver_spy = Mock(resolve_name=stalled_resolution)
        with (
            patch("taskonaut.error_reporting.Resolver", return_value=resolver_spy),
            patch("taskonaut.error_reporting._DELIVERY_SECONDS", 0.1),
            patch("taskonaut.error_reporting._SEND_INTERVAL", 0),
            patch.object(loop, "getaddrinfo", side_effect=AssertionError("shared executor DNS")) as getaddrinfo,
            patch("taskonaut.error_reporting.asyncio.open_connection") as connect,
            patch("taskonaut.error_reporting.log_event") as log,
        ):
            worker = asyncio.create_task(reporter.run())
            try:
                await asyncio.wait_for(reporter._queue.join(), timeout=2)
            finally:
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
        self.assertEqual(outcomes, ["finished", "finished"])
        self.assertGreaterEqual(len(queries), 2)
        getaddrinfo.assert_not_awaited()
        connect.assert_not_awaited()
        self.assertEqual([call.kwargs["outcome"] for call in log.call_args_list], ["timeout", "timeout"])


class WorkflowDispatchTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_outcomes_preserve_retry_decision_and_trace_link(self):
        from taskonaut.worker import _start_turn

        tracer, exporter = recording_tracer()
        runtime = SimpleNamespace(
            database=SimpleNamespace(tracer=tracer),
            settings=SimpleNamespace(temporal_queue="fixture-queue"),
            product_config=SimpleNamespace(role="coordinator"),
        )
        turn = SimpleNamespace(id="fixture-turn", workflow_id="fixture-workflow")
        for error, outcome, dispatched in (
            (None, "started", True),
            (WorkflowAlreadyStartedError(turn.workflow_id, "TurnWorkflow"), "already_started", True),
            (TimeoutError("private-temporal-detail"), "timeout", False),
            (RPCError("private-temporal-detail", RPCStatusCode.UNAVAILABLE, b""), "unavailable", False),
            (RPCError("private-temporal-detail", RPCStatusCode.RESOURCE_EXHAUSTED, b""), "throttled", False),
            (RPCError("private-temporal-detail", RPCStatusCode.PERMISSION_DENIED, b""), "rpc_error", False),
            (asyncio.CancelledError(), "cancelled", None),
        ):
            with self.subTest(outcome=outcome):
                capture = io.StringIO()
                configure_logging(stream=capture, force=True)
                exporter.clear()
                client = SimpleNamespace(start_workflow=AsyncMock(side_effect=error))
                try:
                    if dispatched is None:
                        with self.assertRaises(asyncio.CancelledError):
                            await _start_turn(runtime, client, turn)
                    else:
                        self.assertEqual(await _start_turn(runtime, client, turn), dispatched)
                finally:
                    configure_logging(stream=io.StringIO(), force=True)
                client.start_workflow.assert_awaited_once()
                [span] = exporter.get_finished_spans()
                [event] = [json.loads(line) for line in capture.getvalue().splitlines()]
                self.assertEqual(event["event"], "temporal.workflow_start")
                self.assertEqual(event["outcome"], span.attributes["taskonaut.temporal.outcome"])
                self.assertEqual(event["trace_id"], format(span.context.trace_id, "032x"))
                self.assertEqual(span.status.status_code == trace.StatusCode.ERROR, dispatched is False)
                self.assertNotIn("private-temporal-detail", capture.getvalue())


class SanitizingSpanTests(unittest.IsolatedAsyncioTestCase):
    def test_dynamic_names_attributes_and_exception_text_are_dropped(self):
        tracer, exporter = recording_tracer()
        with (
            self.assertRaises(RuntimeError),
            tracer.start_as_current_span(
                "prompt.echo", attributes={"taskonaut.prompt": "private", "http.request.method": "POST"},
            ) as span,
        ):
            span.set_attribute("taskonaut.content", "private")
            span.set_attribute("taskonaut.history.db.acquire_us", "private")
            span.set_attribute("taskonaut.history.db.statement_count", -1)
            span.record_exception(RuntimeError("private"))
            span.add_event("private")
            raise RuntimeError("private")
        recorded = exporter.get_finished_spans()[0]
        self.assertEqual(recorded.name, "temporal.operation")
        self.assertEqual(dict(recorded.attributes), {
            "http.request.method": "POST", "taskonaut.error.reason": "other",
        })
        self.assertEqual(recorded.events, ())
        self.assertEqual(recorded.status.status_code, trace.StatusCode.ERROR)
        self.assertIsNone(recorded.status.description)

    async def test_sdk_error_span_retains_only_bounded_rpc_category(self):
        tracer, exporter = recording_tracer()
        error = RPCError(
            "private endpoint https://fixture.example/secret", RPCStatusCode.UNAVAILABLE, b"",
        )

        outbound = SimpleNamespace(signal_workflow=AsyncMock(side_effect=error))
        client = CorrelationTracing(tracer).intercept_client(outbound)
        with self.assertRaises(RPCError):
            await client.signal_workflow(SignalWorkflowInput(
                id="fixture-workflow", run_id=None, signal="__temporal_workflow_stream_publish",
                args=(), headers={}, rpc_metadata={}, rpc_timeout=None,
            ))
        outbound.signal_workflow.assert_awaited_once()
        recorded = exporter.get_finished_spans()[0]
        self.assertEqual(recorded.name, "temporal.SignalWorkflow")
        self.assertEqual(recorded.status.status_code, trace.StatusCode.ERROR)
        self.assertIsNone(recorded.status.description)
        self.assertEqual(recorded.events, ())
        self.assertEqual(dict(recorded.attributes), {
            "temporalWorkflowID": "fixture-workflow", "taskonaut.error.reason": "rpc_unavailable",
        })
        self.assertNotIn("private", repr(recorded.attributes))

    def test_error_span_reason_categories_are_bounded(self):
        for error, reason in (
            (RPCError("private", RPCStatusCode.NOT_FOUND, b""), "rpc_not_found"),
            (TimeoutError("private"), "timeout"),
            (asyncio.CancelledError(), "cancelled"),
            (RuntimeError("private"), "other"),
        ):
            with self.subTest(reason=reason):
                tracer, exporter = recording_tracer()
                with self.assertRaises(type(error)), tracer.start_as_current_span("temporal.operation"):
                    raise error
                [recorded] = exporter.get_finished_spans()
                self.assertEqual(dict(recorded.attributes), {"taskonaut.error.reason": reason})

    def test_connector_status_stays_on_provider_span_and_omits_error_content(self):
        from app.connector_errors import ConnectorError

        for status in (404, 503, None, "private", 600):
            tracer, exporter = recording_tracer()
            with (self.subTest(status=status), self.assertRaises(ConnectorError),
                  tracer.start_as_current_span("taskonaut.tool.attempt"),
                  tracer.start_as_current_span("taskonaut.connector.request")):
                raise ConnectorError("private", status_code=status)
            provider, tool = exporter.get_finished_spans()
            expected = {"taskonaut.error.reason": "connector_error"}
            self.assertEqual(dict(tool.attributes), expected)
            if status in (404, 503):
                expected["http.response.status_code"] = status
            self.assertEqual(dict(provider.attributes), expected)
            self.assertIsNone(provider.status.description)
            self.assertFalse(provider.events)

    def test_free_form_error_reason_attribute_is_dropped(self):
        tracer, exporter = recording_tracer()
        with tracer.start_as_current_span("temporal.operation") as span:
            span.set_attribute("taskonaut.error.reason", "private free-form reason")
        recorded = exporter.get_finished_spans()[0]
        self.assertNotIn("taskonaut.error.reason", recorded.attributes)


class ExportTargetTests(unittest.TestCase):
    def test_in_cluster_collector_is_accepted_without_a_key(self):
        validate_lens_pair("http://otel-collector.monitoring.svc.cluster.local:4318/v1/traces", "")

    def test_authenticated_destination_requires_https(self):
        validate_lens_pair("https://lens.example/lens-ingest/v1/traces", "synthetic-key")
        with self.assertRaises(ValueError):
            validate_lens_pair("http://collector.internal:4318/v1/traces", "synthetic-key")

    def test_incomplete_or_untrusted_destinations_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_lens_pair("", "synthetic-key")
        with self.assertRaises(ValueError):
            validate_lens_pair("https://lens.example/v1/traces?tenant=one", "synthetic-key")
        with self.assertRaises(ValueError):
            validate_lens_pair("https://user:pass@lens.example/v1/traces", "synthetic-key")
        with self.assertRaises(ValueError):
            validate_lens_pair("https://lens.example/ingest", "synthetic-key")


class HistoryPhaseSpanTests(unittest.IsolatedAsyncioTestCase):
    """The history listing traces its read and authority boundaries without content."""

    async def asyncSetUp(self):
        self.directory = TemporaryDirectory(prefix="history-phases-")
        self.addCleanup(self.directory.cleanup)
        token = Path(self.directory.name) / "runner-token"
        token.write_text("test-runner-token\n")
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:", product_mode="standalone",
            database_schema="", default_model="test", runner_bindings=[], runner_capacity=[],
            runner_identity_token_file=token,
        ))
        self.addAsyncCleanup(self.runtime.close)
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.addCleanup(provider.shutdown)
        self.exporter = exporter
        self.runtime.database.tracer = SafeTracer(provider.get_tracer("test"))
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
            db.add(user)
            await db.flush()
            db.add(Session(
                id="session-one", owner_id=user.id, title="Private title", model="test-model",
                visibility="private",
            ))
            cookie, csrf = self.runtime.security.issue_session(user.id, user.auth_version)
        self.cookie = cookie
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, run_dispatcher=False)),
            base_url="http://test", cookies={COOKIE: cookie}, headers={"x-taskonaut-csrf": csrf},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_listing_phases_are_fixed_name_children_without_content(self):
        response = await self.client.get("/api/history/sessions")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["sessions"]], ["session-one"])
        spans = self.exporter.get_finished_spans()
        http = next(span for span in spans if span.name == "taskonaut.http.request")
        names = [span.name for span in spans]
        self.assertEqual(names.count("taskonaut.history.actor"), 1)
        self.assertEqual(names.count("taskonaut.history.authority"), 4)
        self.assertEqual(names.count("taskonaut.history.native"), 1)
        self.assertEqual(names.count("taskonaut.history.recheck"), 2)
        self.assertNotIn("taskonaut.history.legacy", names)
        parents = {span.context.span_id: span.name for span in spans}
        for span in spans:
            if not span.name.startswith("taskonaut.history."):
                continue
            parent = parents[span.parent.span_id]
            nested = {
                "taskonaut.history.authority": "taskonaut.history.recheck",
                "taskonaut.history.recheck": "taskonaut.history.native",
            }
            self.assertIn(parent, (http.name, nested.get(span.name)))
            self.assertEqual(span.context.trace_id, http.context.trace_id)
            self.assertGreater(span.end_time, span.start_time)
            self.assertEqual(dict(span.attributes), {})
            self.assertEqual(span.events, ())
            self.assertEqual(span.status.status_code, trace.StatusCode.UNSET)
        recorded = " ".join(
            f"{span.name} {dict(span.attributes)} {span.status.description or ''}" for span in spans
        )
        for content in ("session-one", "Private title", self.cookie):
            self.assertNotIn(content, recorded)

    async def test_detail_read_emits_no_phase_spans(self):
        response = await self.client.get("/api/history/sessions/session-one", params={"source": "native"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [span.name for span in self.exporter.get_finished_spans()], ["taskonaut.http.request"],
        )

    async def test_final_child_authority_check_is_timed_and_drops_revoked_row(self):
        page = {
            "sessions": [{
                "id": "session-one", "key": "native:session-one", "source": "native", "parent_session_id": "parent",
            }],
            "has_more": False, "next_offset": None,
        }
        with (
            patch.object(ProductReadService, "native_list", AsyncMock(return_value=page)),
            patch.object(ProductReadService, "native_ancestors", AsyncMock(return_value=[])),
            patch.object(ProductReadService, "native_recheck", AsyncMock(side_effect=[{"session-one"}, set()])),
        ):
            response = await self.client.get("/api/history/sessions", params={"source": "native"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["sessions"], [])
        names = [span.name for span in self.exporter.get_finished_spans()]
        self.assertEqual(names.count("taskonaut.history.recheck"), 2)


class HistoryLegacyPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tracer, self.exporter = recording_tracer()
        self.user = SimpleNamespace(id="actor", auth_version=1)

    def service(self):
        return ProductReadService(SimpleNamespace(
            product_identity=None,
            product_history=SimpleNamespace(
                sessions=AsyncMock(return_value={
                    "sessions": [{"id": "legacy-one", "parent_session_id": None}],
                    "has_more": False, "next_offset": None,
                }),
                recheck=AsyncMock(return_value={"legacy-one"}),
            ),
            product_files=None,
            product_continuations=None,
            database=SimpleNamespace(user=AsyncMock(return_value=self.user), tracer=self.tracer),
        ))

    async def test_legacy_read_is_its_own_child_span(self):
        service = self.service()
        scope = {"route": SimpleNamespace(operation_id="listHistorySessions")}
        with self.tracer.start_as_current_span(
            "taskonaut.http.request", kind=trace.SpanKind.SERVER,
        ) as http:
            page = await service.listing(
                Reader(self.user, SimpleNamespace()), source="legacy", request_scope=scope,
            )
        self.assertEqual([row["key"] for row in page["sessions"]], ["legacy:legacy-one"])
        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        legacy = spans["taskonaut.history.legacy"]
        self.assertEqual(legacy.parent.span_id, http.get_span_context().span_id)
        self.assertGreater(legacy.end_time, legacy.start_time)
        self.assertEqual(dict(legacy.attributes), {})
        self.assertEqual(legacy.events, ())
        self.assertEqual(legacy.status.status_code, trace.StatusCode.UNSET)

    async def test_another_operation_gains_no_phase_span(self):
        self.exporter.clear()
        with self.tracer.start_as_current_span("taskonaut.http.request", kind=trace.SpanKind.SERVER):
            await self.service().listing(
                Reader(self.user, SimpleNamespace()), source="legacy",
                request_scope={"route": SimpleNamespace(operation_id="searchHistory")},
            )
        self.assertEqual([span.name for span in self.exporter.get_finished_spans()], ["taskonaut.http.request"])


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "Disposable PostgreSQL is not configured")
class DatabaseTimingPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def test_connector_request_separates_live_checks_and_omits_content(self):
        from taskonaut.product_connector_execution import _Invocation

        engine = create_engine(os.environ["TASKONAUT_TEST_POSTGRES"])
        self.addAsyncCleanup(engine.dispose)
        tracer, exporter = recording_tracer()

        async def authorize():
            with (
                database_phase("connector", "authorize", owned_tracer=tracer),
                history_phase(None, "recheck", owned_tracer=tracer),
            ):
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1 /* private check */"))

        async def request(method, path):
            return path

        invocation = _Invocation(None, authorize, recheck=True, owned_tracer=tracer)
        with tracer.start_as_current_span("taskonaut.tool.attempt"):
            result = await invocation.guarded(request)("GET", "/private-path")
        self.assertEqual(result, "/private-path")
        before, provider, after, tool = exporter.get_finished_spans()
        self.assertEqual(provider.name, "taskonaut.connector.request")
        self.assertFalse(provider.attributes)
        for check in (before, after):
            self.assertEqual(check.name, "taskonaut.connector.authorize")
            self.assertEqual(check.attributes.keys(), {k for k in DB_ATTRIBUTES if k.startswith("taskonaut.connector.")})
            self.assertEqual(check.attributes["taskonaut.connector.db.statement_count"], 1)
            self.assertEqual(check.attributes["taskonaut.connector.db.acquire_count"], 1)
        for span in (before, provider, after):
            self.assertEqual(span.parent.span_id, tool.context.span_id)
            self.assertFalse(span.events)

    async def test_pool_wait_and_statements_are_separate_and_content_free(self):
        engine = create_engine(os.environ["TASKONAUT_TEST_POSTGRES"], pool_size=1, max_overflow=0)
        self.addAsyncCleanup(engine.dispose)
        tracer, exporter = recording_tracer()
        scope = {"route": SimpleNamespace(operation_id="listHistorySessions")}
        waiting = asyncio.Event()

        async def read():
            with history_phase(scope, "native", owned_tracer=tracer):
                waiting.set()
                async with engine.connect() as conn:
                    value = await conn.scalar(
                        text("SELECT CAST(:value AS text) FROM pg_sleep(0.03) /* private-statement */"),
                        {"value": "private-parameter"},
                    )
                    self.assertEqual(value, "private-parameter")
                    with (
                        history_phase(None, "authority", owned_tracer=tracer),
                        self.assertRaises(DBAPIError),
                    ):
                        await conn.execute(text("SELECT 1 / 0 /* private-failure */"))

        async with asyncio.timeout(10), asyncio.TaskGroup() as group, engine.connect():
            pending = group.create_task(read())
            await waiting.wait()
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), 0.05)

        spans = {span.name: span for span in exporter.get_finished_spans()}
        native = spans["taskonaut.history.native"]
        authority = spans["taskonaut.history.authority"]
        self.assertEqual(authority.parent.span_id, native.context.span_id)
        for span in (native, authority):
            self.assertEqual(span.attributes.keys(), {k for k in DB_ATTRIBUTES if k.startswith("taskonaut.history.")})
            self.assertTrue(all(type(value) is int and value >= 0 for value in span.attributes.values()))
            self.assertEqual(span.events, ())
        self.assertEqual(native.attributes["taskonaut.history.db.acquire_count"], 1)
        self.assertGreaterEqual(native.attributes["taskonaut.history.db.acquire_us"], 50_000)
        self.assertEqual(native.attributes["taskonaut.history.db.statement_count"], 1)
        self.assertGreaterEqual(native.attributes["taskonaut.history.db.statement_us"], 30_000)
        self.assertEqual(authority.attributes["taskonaut.history.db.acquire_count"], 0)
        self.assertEqual(authority.attributes["taskonaut.history.db.statement_count"], 1)

class TemporalInterceptorOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """One connection registers correlation tracing once for client and worker."""

    def runtime_stub(self, tracer):
        return SimpleNamespace(
            client=None,
            settings=SimpleNamespace(
                temporal_address="127.0.0.1:7233", temporal_namespace="default",
                temporal_tls=False, temporal_api_key=SimpleNamespace(get_secret_value=lambda: ""),
                data_dir=Path("."),
            ),
            security=None, objects=None,
            database=SimpleNamespace(tracer=tracer),
        )

    def _worker_interceptors(self):
        from taskonaut.worker import worker_interceptors

        return worker_interceptors(SimpleNamespace(database=Mock()))

    async def _assert_single_correlation_spans(self, interceptors, exporter):
        from temporalio.worker import Worker
        from test_connector_sandbox import _start_time_skipping
        from tracing_fixture import TracingFixtureWorkflow, tracing_fixture_activity

        queue = f"trace-fixture-{uuid.uuid4()}"
        async with (
            await _start_time_skipping(
                interceptors=interceptors,
            ) as env,
            Worker(
                env.client, task_queue=queue, workflows=[TracingFixtureWorkflow],
                interceptors=self._worker_interceptors(),
            ),
            Worker(
                env.client, task_queue=f"{queue}-control", activities=[tracing_fixture_activity],
                interceptors=self._worker_interceptors(),
            ),
        ):
            with trace.use_span(trace.NonRecordingSpan(span_context()), end_on_exit=False):
                result = await env.client.execute_workflow(
                    TracingFixtureWorkflow.run, id=queue, task_queue=queue,
                    execution_timeout=timedelta(seconds=20),
                )
        self.assertEqual(result, "fixture-result")
        spans = exporter.get_finished_spans()
        names = [span.name for span in spans]
        self.assertEqual(names.count("temporal.StartActivity"), 1, names)
        self.assertEqual(names.count("temporal.RunActivity"), 1, names)
        for name in ("temporal.StartActivity", "temporal.RunActivity"):
            [span] = [item for item in spans if item.name == name]
            self.assertEqual(span.context.trace_id, int(INBOUND_TRACE, 16))

    async def test_connection_owns_the_single_correlation_interceptor(self):
        tracer, exporter = recording_tracer()
        runtime = self.runtime_stub(tracer)
        with (
            patch("taskonaut.runtime.encrypted_converter", return_value=object()),
            patch("taskonaut.runtime.Client.connect", new=AsyncMock(return_value=object())) as connect,
        ):
            await Runtime.connect(runtime)
        client = connect.await_args.kwargs["interceptors"]
        self.assertEqual(sum(isinstance(item, CorrelationTracing) for item in client), 1)
        # temporalio prepends client interceptors to the worker list, so the
        # worker must not register a second correlation interceptor.
        self.assertFalse(any(isinstance(item, CorrelationTracing) for item in self._worker_interceptors()))
        await self._assert_single_correlation_spans(client, exporter)

    async def test_local_dev_environment_owns_the_single_correlation_interceptor(self):
        from taskonaut.cli import _local_environment

        tracer, exporter = recording_tracer()
        runtime = self.runtime_stub(tracer)
        with (
            patch("taskonaut.storage.encrypted_converter", return_value=object()),
            patch("temporalio.testing.WorkflowEnvironment.start_local",
                  new=AsyncMock(return_value=object())) as start_local,
        ):
            await _local_environment(runtime.settings, runtime)
        interceptors = start_local.await_args.kwargs["interceptors"]
        self.assertEqual(sum(isinstance(item, CorrelationTracing) for item in interceptors), 1)
        await self._assert_single_correlation_spans(interceptors, exporter)

    async def test_worker_interceptors_keep_authority_and_capacity(self):
        from taskonaut.execution import ExecutionAuthority
        from taskonaut.worker_capacity import ActivityCapacity

        interceptors = self._worker_interceptors()
        self.assertFalse(any(isinstance(item, CorrelationTracing) for item in interceptors))
        self.assertTrue(any(isinstance(item, ExecutionAuthority) for item in interceptors))
        self.assertTrue(any(isinstance(item, ActivityCapacity) for item in interceptors))
