"""Graph output holds settle with the bytes the consumer actually received."""

import hashlib
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2 as httpx
from opentelemetry import trace

from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceUsageTransport,
    ObservedStream,
)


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
        admission=None, feed=lambda _chunk: None, end_attempt=lambda: None,
        finish=AsyncMock(), persist=AsyncMock(), start_attempt=lambda _route: None,
    )


class StreamClosureTests(unittest.IsolatedAsyncioTestCase):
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
            capture=lambda _request: capture, foreground=False,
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


if __name__ == "__main__":
    unittest.main()
