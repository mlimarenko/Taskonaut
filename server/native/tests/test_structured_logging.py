"""Structured logging, redaction, fingerprint and event emission behavior."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, use_span

from taskonaut import structured_logging
from taskonaut.runtime import Runtime
from taskonaut.structured_logging import (
    JsonFormatter,
    configure_logging,
    exception_evidence,
    fingerprint,
    log_event,
    redact_text,
)

TRACE_ID = 0x0123456789ABCDEF0123456789ABCDEF
SPAN_ID = 0x0123456789ABCDEF


def _record(level: int, message: str, *, event: str | None = None, fields: dict | None = None) -> logging.LogRecord:
    record = logging.LogRecord("taskonaut", level, __file__, 1, message, (), None)
    if event is not None:
        record.taskonaut_event = event
    if fields is not None:
        record.taskonaut_fields = fields
    return record


def _raise_value_error(message: str = "boom") -> None:
    raise ValueError(message)


def _raise_runtime_error() -> None:
    raise RuntimeError("boom")


def _capture(function) -> BaseException:
    try:
        function()
    except BaseException as error:  # noqa: BLE001 - test helper
        return error
    raise AssertionError("function did not raise")


class FormatterTest(unittest.TestCase):
    def format(self, record: logging.LogRecord) -> dict:
        return json.loads(JsonFormatter().format(record))

    def test_envelope_and_severity_mapping(self):
        with patch.dict(os.environ, {"TASKONAUT_BUILD_SHA": "a" * 40}, clear=False):
            cases = [
                (logging.DEBUG, "debug"), (logging.INFO, "info"), (logging.WARNING, "warn"),
                (logging.ERROR, "error"), (logging.CRITICAL, "fatal"),
            ]
            for level, expected in cases:
                payload = self.format(_record(level, "message", event="http.request", fields={"status": 200}))
                self.assertEqual(payload["level"], expected)
                self.assertEqual(payload["release"], "a" * 40)
                self.assertEqual(payload["event"], "http.request")
                self.assertEqual(payload["message"], "message")
                self.assertEqual(payload["status"], 200)
                self.assertEqual(payload["trace_id"], "")
                self.assertEqual(payload["span_id"], "")
                self.assertRegex(payload["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
                self.assertEqual(payload["service.name"], payload["service.name"])

    def test_release_falls_back_to_dev(self):
        with patch.dict(os.environ, {}, clear=True):
            payload = self.format(_record(logging.INFO, "message"))
        self.assertEqual(payload["release"], "dev")

    def test_trace_and_span_ids_inside_span(self):
        context = SpanContext(
            trace_id=TRACE_ID, span_id=SPAN_ID, is_remote=False, trace_flags=TraceFlags.SAMPLED,
        )
        with use_span(NonRecordingSpan(context)):
            payload = self.format(_record(logging.INFO, "message"))
        self.assertEqual(payload["trace_id"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(payload["span_id"], "0123456789abcdef")

    def test_background_identity_and_protected_request_id(self):
        stream = io.StringIO()
        with patch.dict(os.environ, {
            "TASKONAUT_RUNTIME_ROLE": "broker", "TASKONAUT_INSTALLATION_ID": "fixture",
        }, clear=True):
            try:
                configure_logging(stream=stream, force=True)
                log_event("exception", "background failure", level="error", request_id="untrusted")
                token = structured_logging.request_id.set("a" * 32)
                try:
                    log_event("exception", "request failure", level="error", request_id="untrusted")
                finally:
                    structured_logging.request_id.reset(token)
            finally:
                configure_logging(stream=io.StringIO(), force=True)
                logging.getLogger().handlers.clear()
                structured_logging._CONFIGURED = False
        background, request = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(background["taskonaut.role"], "broker")
        self.assertEqual(background["taskonaut.installation.id"], "fixture")
        self.assertNotIn("request_id", background)
        self.assertEqual(request["request_id"], "a" * 32)

    def test_redacts_bearer_token_and_email(self):
        text = "Authorization: Bearer abc.def.ghi user@example.com"
        redacted = redact_text(text)
        self.assertNotIn("abc.def.ghi", redacted)
        self.assertNotIn("user@example.com", redacted)
        payload = self.format(_record(logging.INFO, text, fields={"note": text}))
        self.assertNotIn("abc.def.ghi", json.dumps(payload))
        self.assertNotIn("user@example.com", json.dumps(payload))

    def test_redacts_secret_pairs_and_url_queries(self):
        payload = self.format(_record(
            logging.INFO,
            "password=hunter2 token: abc123 https://api.example.test/callback?access_token=unsafe",
            fields={"cookie": "session=secret"},
        ))
        rendered = json.dumps(payload)
        self.assertNotIn("hunter2", rendered)
        self.assertNotIn("abc123", rendered)
        self.assertNotIn("unsafe", rendered)
        self.assertIn("?[redacted]", rendered)

    def test_fingerprint_is_stable_per_stack_and_ignores_message(self):
        first = fingerprint(_capture(lambda: _raise_value_error()))
        second = fingerprint(_capture(lambda: _raise_value_error("different message")))
        other = fingerprint(_capture(_raise_runtime_error))
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertEqual(len(first), 16)

    def test_exception_evidence_excludes_message_and_keeps_normalized_frames(self):
        error = _capture(lambda: _raise_value_error("private detail"))
        evidence = exception_evidence(error)
        self.assertEqual(set(evidence), {"exception_type", "stack", "fingerprint"})
        self.assertEqual(evidence["exception_type"], "ValueError")
        self.assertEqual(evidence["fingerprint"], fingerprint(error))
        self.assertTrue(evidence["stack"])
        self.assertTrue(all("/" not in frame for frame in evidence["stack"]))
        self.assertNotIn("private detail", json.dumps(evidence))

    def test_log_event_is_one_json_line_with_redaction(self):
        stream = io.StringIO()
        try:
            configure_logging(stream=stream, force=True)
            log_event("test.event", "contact user@example.com", level="warning", note="Bearer secret-token")
        finally:
            configure_logging(stream=io.StringIO(), force=True)
            configuration = logging.getLogger()
            configuration.handlers.clear()
            structured_logging._CONFIGURED = False
        lines = [line for line in stream.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["event"], "test.event")
        self.assertEqual(payload["level"], "warn")
        self.assertNotIn("user@example.com", lines[0])
        self.assertNotIn("secret-token", lines[0])

    def test_legacy_uvicorn_descendant_logger_yields_one_json_line(self):
        stream = io.StringIO()
        original = {
            name: (logging.getLogger(name).handlers[:], logging.getLogger(name).level, logging.getLogger(name).propagate)
            for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access")
        }
        try:
            configure_logging(stream=stream, force=True)
            logging.getLogger("uvicorn.error.taskonaut.scheduling").warning("scheduler says hello")
        finally:
            for name, (handlers, level, propagate) in original.items():
                logger = logging.getLogger(name)
                logger.handlers[:] = handlers
                logger.setLevel(level)
                logger.propagate = propagate
            structured_logging._CONFIGURED = False
        lines = [line for line in stream.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1, lines)
        payload = json.loads(lines[0])
        self.assertEqual(payload["level"], "warn")
        self.assertEqual(payload["message"], "scheduler says hello")
        self.assertEqual(payload["event"], "log")


class StartupFailureEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stream = io.StringIO()
        environment = patch.dict(os.environ, {
            "TASKONAUT_RUNTIME_ROLE": "broker", "TASKONAUT_BUILD_SHA": "a" * 40,
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        configure_logging(stream=self.stream, force=True)

    def tearDown(self):
        configure_logging(stream=io.StringIO(), force=True)
        logging.getLogger().handlers.clear()
        structured_logging._CONFIGURED = False

    def runtime(self, start):
        runtime = Runtime.__new__(Runtime)
        runtime.product = None
        runtime.database = SimpleNamespace(start=start)
        runtime.close = AsyncMock()
        return runtime

    async def test_start_failure_logs_bounded_evidence_and_preserves_propagation(self):
        def fail(depth: int) -> None:
            if depth:
                return fail(depth - 1)
            local_secret = "raw-local-value"
            raise RuntimeError(f"raw-exception-message raw-argument token=secret {local_secret}")

        async def failing_start() -> None:
            fail(10)

        runtime = self.runtime(failing_start)
        caught = None
        try:
            await runtime.start()
        except RuntimeError as error:
            caught = error
        self.assertIsInstance(caught, RuntimeError)
        self.assertIsNotNone(caught.__traceback__)
        lines = [line for line in self.stream.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1, lines)
        payload = json.loads(lines[0])
        self.assertEqual(payload["event"], "exception")
        self.assertEqual(payload["level"], "error")
        self.assertFalse(payload["handled"])
        self.assertEqual(payload["exception_type"], "RuntimeError")
        self.assertEqual(payload["fingerprint"], fingerprint(caught))
        self.assertTrue(payload["stack"])
        self.assertEqual(payload["stack"][-1].split(" in ")[-1], "fail")
        self.assertTrue(all("/" not in frame for frame in payload["stack"]))
        self.assertNotIn("exception_message", payload)
        for secret in ("raw-exception-message", "raw-argument", "token=secret", "raw-local-value"):
            self.assertNotIn(secret, lines[0])
        runtime.close.assert_awaited_once_with()

    async def test_unavailable_trace_does_not_mask_failure_or_skip_cleanup(self):
        error = RuntimeError()
        runtime = self.runtime(AsyncMock(side_effect=error))
        with patch("taskonaut.runtime.exception_evidence", side_effect=ValueError), self.assertRaises(RuntimeError) as raised:
            await runtime.start()
        self.assertIs(raised.exception, error)
        runtime.close.assert_awaited_once_with()

    async def test_cancelled_start_still_closes_and_propagates(self):
        cancelled = asyncio.CancelledError()

        runtime = self.runtime(AsyncMock(side_effect=cancelled))
        with self.assertRaises(asyncio.CancelledError) as raised:
            await runtime.start()
        self.assertIs(raised.exception, cancelled)
        runtime.close.assert_awaited_once_with()
        self.assertEqual(self.stream.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
