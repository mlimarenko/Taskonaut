"""One content-free trace across HTTP, application logs and the export target."""

import io
import json
import logging
import unittest

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from taskonaut import structured_logging
from taskonaut.lens_config import validate_lens_pair
from taskonaut.structured_logging import configure_logging
from taskonaut.telemetry import RequestTracing, SafeTracer

INBOUND = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
INBOUND_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


def recording_tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return SafeTracer(provider.get_tracer("test")), exporter


def traced_app(tracer: SafeTracer, *, role: str = "api", raise_app_exceptions: bool = True) -> httpx.AsyncClient:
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

    app.add_middleware(RequestTracing, owned_tracer=tracer, role=role)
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
        async with traced_app(tracer) as client:
            with self.assertRaises(RuntimeError):
                await client.get("/api/items/boom")
        [access] = self.records("http.request")
        self.assertEqual((access["method"], access["route"], access["status"]), ("GET", "/api/items/{item_id}", 500))
        [failure] = self.records("exception")
        self.assertFalse(failure["handled"])
        self.assertEqual(failure["exception_type"], "RuntimeError")
        self.assertEqual(failure["route"], "/api/items/{item_id}")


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
