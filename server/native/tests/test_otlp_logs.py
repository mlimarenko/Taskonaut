import logging
import os
import unittest
from unittest.mock import patch

from opentelemetry import trace
from opentelemetry.sdk._logs.export import LogExportResult

from taskonaut import otlp_logs
from taskonaut.structured_logging import JsonFormatter, log_event


class EndpointTests(unittest.TestCase):
    def test_endpoint_requires_otlp_opt_in_and_exact_logs_path(self):
        self.assertIsNone(otlp_logs.configured_endpoint({}))
        self.assertIsNone(otlp_logs.configured_endpoint({
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://logs.example/v1/traces",
        }))
        self.assertIsNone(otlp_logs.configured_endpoint({
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://logs.example/v1/logs",
        }))
        self.assertIsNone(otlp_logs.configured_endpoint({
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://logs.example/v1/logs?token=x",
        }))
        self.assertEqual(
            otlp_logs.configured_endpoint({
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://logs.example/v1/logs",
            }),
            "https://logs.example/v1/logs",
        )
        self.assertEqual(
            otlp_logs.configured_endpoint({
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "https://logs.example",
            }),
            "https://logs.example/v1/logs",
        )
        self.assertEqual(
            otlp_logs.configured_endpoint({
                "OTEL_LOGS_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector.monitoring.svc:4318",
            }),
            "http://otel-collector.monitoring.svc:4318/v1/logs",
        )


class HandlerTests(unittest.TestCase):
    def test_handler_redacts_fields_and_preserves_correlation(self):
        handler = otlp_logs._OtlpLogHandler(logger_provider=None)
        handler.setFormatter(JsonFormatter())
        record = logging.LogRecord(
            "taskonaut", logging.ERROR, __file__, 1, "password=secret", (), None,
        )
        record.taskonaut_event = "inference.error"
        record.taskonaut_fields = {"token": "Bearer abc", "count": 2}
        context = trace.SpanContext(
            trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
            span_id=0x00F067AA0BA902B7,
            is_remote=False,
            trace_flags=trace.TraceFlags(1),
        )
        with trace.use_span(trace.NonRecordingSpan(context)):
            translated = handler._translate(record)
        self.assertNotIn("secret", translated.body)
        self.assertNotIn("Bearer abc", str(translated.attributes))
        self.assertEqual(translated.attributes["event"], "inference.error")
        self.assertEqual(translated.attributes["token"], "Bearer [redacted]")
        self.assertEqual(translated.attributes["count"], 2)
        self.assertEqual(translated.attributes["trace_id"], "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(translated.attributes["span_id"], "00f067aa0ba902b7")


class FakeExporter:
    def __init__(self):
        self.batches = []
        self.shutdown_called = False

    def export(self, batch):
        self.batches.append(list(batch))
        return LogExportResult.SUCCESS

    def shutdown(self):
        self.shutdown_called = True

    def force_flush(self, timeout_millis=30000):
        return True


class ExportTests(unittest.TestCase):
    def tearDown(self):
        otlp_logs.shutdown()

    def test_one_record_reaches_the_configured_exporter(self):
        fake = FakeExporter()
        environment = {
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://logs.example/v1/logs",
            "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=example,host.name=test.example",
        }
        with (
            patch.dict(os.environ, environment, clear=False),
            patch("taskonaut.otlp_logs.OTLPLogExporter", return_value=fake),
        ):
            root = logging.getLogger()
            previous_level = root.level
            root.setLevel(logging.INFO)
            try:
                otlp_logs.shutdown()
                otlp_logs.configure()
                log_event("test.event", "hello", value=1)
                otlp_logs.shutdown()
            finally:
                root.setLevel(previous_level)
        self.assertTrue(fake.batches)
        records = [item.log_record for batch in fake.batches for item in batch]
        self.assertTrue(any(record.body and "hello" in record.body for record in records))
        record = next(record for record in records if record.body and "hello" in record.body)
        self.assertEqual(record.attributes["event"], "test.event")
        self.assertEqual(record.attributes["value"], 1)


if __name__ == "__main__":
    unittest.main()
