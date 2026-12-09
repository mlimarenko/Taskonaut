"""One content-free trace across HTTP, application logs and the export target."""

import asyncio
import io
import json
import logging
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import httpx
from dns.asyncresolver import Resolver
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.requests import ClientDisconnect, Request

from taskonaut import structured_logging
from taskonaut.error_reporting import ApiErrorReporter, ApiErrorReporting
from taskonaut.lens_config import validate_lens_pair
from taskonaut.structured_logging import configure_logging
from taskonaut.telemetry import RequestTracing, SafeTracer

INBOUND = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
INBOUND_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
INBOUND_SPAN = "00f067aa0ba902b7"


REPORT_METADATA = {"release": "a" * 40, "environment": "dev", "service": "taskonaut"}


def span_context(trace_id=INBOUND_TRACE, span_id=INBOUND_SPAN):
    return trace.SpanContext(
        trace_id=int(trace_id, 16), span_id=int(span_id, 16),
        is_remote=False, trace_flags=trace.TraceFlags.SAMPLED,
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
        self.assertEqual((access["method"], access["route"], access["status"]), ("GET", "/api/items/{item_id}", 500))
        [failure] = self.records("exception")
        self.assertFalse(failure["handled"])
        self.assertEqual(failure["exception_type"], "RuntimeError")
        self.assertEqual(failure["route"], "/api/items/{item_id}")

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
        tracer, _ = recording_tracer()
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
        writer = Mock()
        writer.drain = AsyncMock()
        answers = Mock()
        answers.addresses_and_families.return_value = (("192.0.2.1", socket.AF_INET),)
        resolver = Mock(resolve_name=AsyncMock(return_value=answers))
        with (
            patch("taskonaut.error_reporting.Resolver", return_value=resolver),
            patch("taskonaut.error_reporting.asyncio.open_connection", return_value=(reader, writer)) as connect,
        ):
            await reporter._send(report)
        resolver.resolve_name.assert_awaited_once_with(host, search=True, lifetime=2.0)
        connect.assert_awaited_once_with("192.0.2.1", 8000, family=socket.AF_INET, flags=socket.AI_NUMERICHOST, limit=1024)
        reader.read.assert_awaited_once_with(1)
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
        writer = Mock()
        writer.drain = AsyncMock()
        answers = Mock()
        answers.addresses_and_families.return_value = (("192.0.2.1", socket.AF_INET),)
        resolver = Mock(resolve_name=AsyncMock(return_value=answers))
        with (
            patch("taskonaut.error_reporting.Resolver", return_value=resolver),
            patch("taskonaut.error_reporting.asyncio.open_connection", return_value=(reader, writer)) as connect,
        ):
            await reporter._send(report)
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


class SanitizingSpanTests(unittest.TestCase):
    def test_dynamic_names_attributes_and_exception_text_are_dropped(self):
        tracer, exporter = recording_tracer()
        with self.assertRaises(RuntimeError):
            with tracer.start_as_current_span(
                "prompt.echo", attributes={"taskonaut.prompt": "private", "http.request.method": "POST"},
            ) as span:
                span.set_attribute("taskonaut.content", "private")
                span.record_exception(RuntimeError("private"))
                span.add_event("private")
                raise RuntimeError("private")
        recorded = exporter.get_finished_spans()[0]
        self.assertEqual(recorded.name, "temporal.operation")
        self.assertEqual(dict(recorded.attributes), {"http.request.method": "POST"})
        self.assertEqual(recorded.events, ())
        self.assertEqual(recorded.status.status_code, trace.StatusCode.ERROR)
        self.assertIsNone(recorded.status.description)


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
