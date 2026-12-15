"""Graph output holds settle with the bytes the consumer actually received."""

import asyncio
import hashlib
import io
import json
import logging
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2 as httpx
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.contracts import RunScope
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsageTransport,
    ObservedStream,
    UsageCapture,
)
from taskonaut.structured_logging import JsonFormatter
from taskonaut.telemetry import SafeTracer


class _Stream:
    def __aiter__(self):
        async def chunks():
            yield b"abc"
            yield b"def"
        return chunks()

    async def aclose(self):
        return None


class _FailingStream:
    def __init__(self, *, before_reading: bool = False):
        self.before_reading = before_reading

    def __aiter__(self):
        async def chunks():
            if self.before_reading:
                raise RuntimeError("The provider stream failed before its body.")
            yield b"abc"
            raise RuntimeError("The provider stream failed mid-body.")
        return chunks()

    async def aclose(self):
        return None


class _RefusingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        raise httpx.ConnectError("The provider refused the connection.", request=request)


class _Database:
    def __init__(self):
        self.graphs = SimpleNamespace(settle_output=AsyncMock())
        self.authorize_scope = AsyncMock()
        self.sessions = SimpleNamespace(begin=self.begin)
        self.settings = SimpleNamespace(product_mode="standalone", inference_acceptance=None, inference_budget=None)

    @asynccontextmanager
    async def begin(self):
        yield object()


def _capture(database, status):
    return SimpleNamespace(
        graph_output=("output", "fingerprint", 100), values={"request_key": "attempt", "status": status},
        span=trace.INVALID_SPAN,
        activity=SimpleNamespace(database=database, scope=SimpleNamespace(graph=None)),
        admission=None, streaming=True, feed=lambda _chunk: None, end_attempt=lambda: None,
        finish=AsyncMock(), persist=AsyncMock(), start_attempt=lambda _route: None,
    )


class StreamClosureTests(unittest.IsolatedAsyncioTestCase):
    async def test_graph_stream_batches_fragments_without_changing_bytes_or_first_response(self):
        class Tokens(_Stream):
            async def __aiter__(self):
                yield b"first"
                for _ in range(1024):
                    yield b"data: token fragment\n\n"

        database = _Database()
        capture = _capture(database, "completed")
        expected = b"first" + b"data: token fragment\n\n" * 1024
        capture.graph_output = ("output", "fingerprint", len(expected))
        observed = []
        capture.feed = observed.append
        chunks = [chunk async for chunk in ObservedStream(Tokens(), capture)]
        self.assertEqual(chunks[0], b"first")
        self.assertLess(len(chunks), 100)
        self.assertEqual(b"".join(chunks), expected)
        self.assertEqual(b"".join(observed), expected)
        self.assertEqual(database.authorize_scope.await_count, len(chunks) + 1)
        receipt = database.graphs.settle_output.await_args.kwargs
        self.assertEqual(receipt["actual_bytes"], len(expected))
        self.assertEqual(receipt["result_digest"], hashlib.sha256(expected).hexdigest())

    async def test_quiet_provider_flushes_pending_output_and_releases_read_on_close(self):
        closed = asyncio.Event()

        class Quiet(_Stream):
            async def __aiter__(self):
                yield b"abc"
                yield b"def"
                try:
                    await asyncio.Event().wait()
                finally:
                    closed.set()

        database = _Database()
        stream = ObservedStream(Quiet(), _capture(database, "pending"))
        iterator = aiter(stream)
        self.assertEqual(await anext(iterator), b"abc")
        self.assertEqual(await asyncio.wait_for(anext(iterator), 1), b"def")
        self.assertFalse(closed.is_set())
        await stream.aclose()
        self.assertTrue(closed.is_set())
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 6)

    async def test_read_finishing_during_authorization_does_not_double_count_processing(self):
        release = asyncio.Event()
        received = asyncio.Event()
        clock = 0

        class Delayed(_Stream):
            async def __aiter__(self):
                yield b"abc"
                yield b"def"
                await release.wait()
                yield b"ghi"

        def feed(chunk):
            nonlocal clock
            clock += 3
            if chunk == b"ghi":
                received.set()

        async def authorize(_scope):
            nonlocal clock
            clock += 5
            if clock == 16:
                release.set()
                await asyncio.wait_for(received.wait(), 1)

        database = _Database()
        database.authorize_scope.side_effect = authorize
        capture = _capture(database, "completed")
        capture.feed = feed
        stream = ObservedStream(Delayed(), capture)
        with patch("taskonaut.inference_usage.time.monotonic_ns", side_effect=lambda: clock):
            self.assertEqual([chunk async for chunk in stream], [b"abc", b"def", b"ghi"])
        self.assertEqual(stream._chunk_processing_ns, 3 * (3 + 5))
        self.assertEqual(stream._upstream_wait_ns, 0)

    async def test_received_usage_precedes_a_provider_failure(self):
        class Broken(_Stream):
            async def __aiter__(self):
                yield b"first"
                yield b'data: {"usage":{"total_tokens":10}}\n\n'
                raise RuntimeError("interrupted")

        capture = _capture(_Database(), "interrupted")
        observed = []
        capture.feed = observed.append
        iterator = aiter(ObservedStream(Broken(), capture))
        self.assertEqual(await anext(iterator), b"first")
        receipt = await anext(iterator)
        self.assertEqual(observed, [b"first", receipt])
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            await anext(iterator)
        capture.finish.assert_awaited_once_with(exhausted=False)

    async def test_revocation_prevents_delivery_of_buffered_graph_output(self):
        database = _Database()
        capture = _capture(database, "interrupted")
        observed = []
        capture.feed = observed.append
        iterator = ObservedStream(_Stream(), capture).__aiter__()
        self.assertEqual(await anext(iterator), b"abc")
        database.authorize_scope.side_effect = PermissionError("revoked")
        with self.assertRaisesRegex(PermissionError, "revoked"):
            await anext(iterator)
        capture.finish.assert_awaited_once_with(exhausted=False)
        self.assertEqual(observed, [b"abc", b"def"])
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 6)

    async def test_admitted_stream_records_disjoint_intervals_before_finishing(self):
        for boundary, upstream_ns in (("eof", 18), ("closed", 7), ("interrupted", 18)):
            with self.subTest(boundary=boundary):
                timestamp = "2026-01-01T00:00:00.010000+00:00"
                clock = 0

                def advance(ns):
                    nonlocal clock
                    clock += ns

                class TimedStream(_Stream):
                    async def __aiter__(self):
                        advance(7)
                        yield b"abc"
                        advance(11)
                        if boundary == "interrupted":
                            raise RuntimeError("private upstream error")

                    async def aclose(self):
                        advance(100)

                database = _Database()
                capture = _capture(database, "pending")
                capture.activity.scope.turn_id = "turn"
                capture.admission = SimpleNamespace(id="broker-attempt", close=AsyncMock())
                capture.feed = lambda _chunk: advance(3)
                database.authorize_scope.side_effect = lambda _scope: advance(5)
                stream = ObservedStream(TimedStream(), capture)

                with patch("taskonaut.inference_usage.time.monotonic_ns", side_effect=lambda: clock), \
                        patch("taskonaut.inference_usage.now", return_value=timestamp), \
                        patch("taskonaut.inference_usage.log_event") as event:
                    def finish(**_):
                        event.assert_called_once()

                    capture.finish.side_effect = finish
                    iterator = aiter(stream)
                    self.assertEqual(await anext(iterator), b"abc")
                    advance(13)
                    if boundary == "closed":
                        await stream.aclose()
                        await iterator.aclose()
                    else:
                        expected_error = StopAsyncIteration if boundary == "eof" else RuntimeError
                        with self.assertRaises(expected_error):
                            await anext(iterator)
                        capture.finish.assert_awaited_once_with(exhausted=boundary == "eof")
                        await stream.aclose()
                    event.assert_called_once_with(
                        "inference.stream_boundary", "inference stream boundary",
                        turn_id="turn", broker_request_id="broker-attempt", boundary=boundary,
                        boundary_at=timestamp, chunks_received=1, upstream_wait_ns=upstream_ns,
                        chunk_processing_ns=8, downstream_pause_ns=13,
                    )

    async def test_completed_stream_closed_before_exhaustion_settles_consumed_bytes(self):
        database = _Database()
        capture = _capture(database, "completed")
        stream = ObservedStream(_Stream(), capture)
        iterator = stream.__aiter__()
        self.assertEqual(await iterator.__anext__(), b"abc")
        await stream.aclose()
        capture.finish.assert_awaited_once_with(exhausted=False)
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 3)
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["result_digest"],
                         hashlib.sha256(b"abc").hexdigest())
        database.authorize_scope.assert_awaited()

    async def test_interrupted_stream_releases_the_bytes_it_consumed(self):
        database = _Database()
        capture = _capture(database, "interrupted")
        stream = ObservedStream(_Stream(), capture)
        iterator = stream.__aiter__()
        await iterator.__anext__()
        await stream.aclose()
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 3)

    async def test_failed_stream_releases_the_bytes_it_consumed(self):
        database = _Database()
        capture = _capture(database, "failed")
        stream = ObservedStream(_FailingStream(), capture)
        with self.assertRaises(RuntimeError):
            async for _chunk in stream:
                pass
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 3)

    async def test_stream_over_its_hold_does_not_forward_the_excess_chunk(self):
        database = _Database()
        capture = _capture(database, "pending")
        capture.graph_output = ("output", "fingerprint", 5)
        consumer = ObservedStream(_Stream(), capture).__aiter__()
        self.assertEqual(await anext(consumer), b"abc")
        with self.assertRaises(GraphBudgetExceeded):
            await anext(consumer)
        database.authorize_scope.assert_awaited()
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 3)
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["result_digest"], hashlib.sha256(b"abc").hexdigest())

    async def test_stream_failed_before_its_body_releases_nothing(self):
        database = _Database()
        capture = _capture(database, "failed")
        stream = ObservedStream(_FailingStream(before_reading=True), capture)
        with self.assertRaises(RuntimeError):
            async for _chunk in stream:
                pass
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 0)
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["result_digest"],
                         hashlib.sha256(b"").hexdigest())

    async def test_failed_dispatch_releases_the_whole_hold_with_zero_bytes(self):
        database = _Database()
        capture = _capture(database, "pending")
        activity = SimpleNamespace(
            database=database, scope=SimpleNamespace(graph=None, model="test"),
            capture=lambda _request: capture, foreground=False, fallback=None,
        )
        transport = InferenceUsageTransport(_RefusingTransport())
        request = httpx.Request("POST", "http://gateway.example/v1/responses", content=b'{"model":"test"}')
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with self.assertRaises(httpx.ConnectError):
                await transport.handle_async_request(request)
        finally:
            INFERENCE_ACTIVITY.reset(token)
        database.graphs.settle_output.assert_awaited_once()
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], 0)

    async def test_attempt_log_uses_the_model_span_on_completion_failure_and_close(self):
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        handler.setFormatter(JsonFormatter())
        event_logger = logging.getLogger("taskonaut")
        self.addCleanup(event_logger.setLevel, event_logger.level)
        event_logger.setLevel(logging.INFO)
        event_logger.addHandler(handler)
        self.addCleanup(event_logger.removeHandler, handler)
        provider = TracerProvider()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.addCleanup(provider.shutdown)
        database = _Database()
        database.tracer = SafeTracer(provider.get_tracer("test"))

        for code, close_early, expected in [
            (200, False, "completed"),
            (429, False, "failed"),
            (200, True, "interrupted"),
            (None, False, "failed"),
        ]:
            with self.subTest(code=code, close_early=close_early):
                output.seek(0)
                output.truncate()
                exporter.clear()
                activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")

                async def respond(request):
                    if code is None:
                        raise httpx.ReadTimeout("private provider timeout", request=request)
                    return httpx.Response(
                        code, request=request,
                        stream=httpx.ByteStream(b'{"model":"private provider model","usage":{"input_tokens":3}}'),
                    )

                transport = InferenceUsageTransport(httpx.MockTransport(respond))
                request = httpx.Request("POST", "http://gateway.example/v1/responses", json={"model": "test"})
                token = INFERENCE_ACTIVITY.set(activity)
                try:
                    with patch.object(UsageCapture, "persist", new_callable=AsyncMock):
                        with database.tracer.start_as_current_span("parent") as parent:
                            if code is None:
                                with self.assertRaises(httpx.ReadTimeout):
                                    await transport.handle_async_request(request)
                            else:
                                response = await transport.handle_async_request(request)
                                if not close_early:
                                    await response.aread()
                                with self.assertNoLogs("opentelemetry.sdk.trace", level="WARNING"):
                                    await response.aclose()
                            self.assertIs(trace.get_current_span(), parent)
                finally:
                    INFERENCE_ACTIVITY.reset(token)
                    await transport.aclose()

                (span,) = [item for item in exporter.get_finished_spans() if item.name == "taskonaut.inference.attempt"]
                context = span.get_span_context()
                self.assertTrue(context.is_valid)
                records = [json.loads(line) for line in output.getvalue().splitlines()]
                (event,) = [row for row in records if row["event"] == "inference.attempt"]
                self.assertEqual(event["trace_id"], f"{context.trace_id:032x}")
                self.assertEqual(event["span_id"], f"{context.span_id:016x}")
                self.assertEqual(event["outcome"], expected)
                self.assertEqual(event["upstream_status"], code)
                upstream_status = (span.attributes or {}).get("http.response.status_code")
                if code is not None:
                    self.assertIs(type(upstream_status), int)
                self.assertEqual(upstream_status, code)
                self.assertEqual(
                    span.status.status_code,
                    trace.StatusCode.UNSET if expected == "completed" else trace.StatusCode.ERROR,
                )
                self.assertNotIn("private provider", output.getvalue())


if __name__ == "__main__":
    unittest.main()
