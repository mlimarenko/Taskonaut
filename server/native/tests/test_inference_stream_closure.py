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
        graph_output=("output", "fingerprint", 100), graph_output_settled=False,
        values={"request_key": "attempt", "status": status},
        span=trace.INVALID_SPAN,
        activity=SimpleNamespace(database=database, scope=SimpleNamespace(graph=None)),
        admission=None, included=False, streaming=True, feed=lambda _chunk: None, end_attempt=lambda: None,
        finish=AsyncMock(), persist=AsyncMock(), start_attempt=lambda _route: None,
    )


class StreamClosureTests(unittest.IsolatedAsyncioTestCase):
    async def test_included_completion_cancellation_conflict_and_timeout_fail_closed(self):
        complete = b'data: {"type":"response.completed","response":{"status":"completed","object":"response","output":[]}}\n\n'
        failed = b'data: {"type":"response.failed","response":{"status":"failed"}}\n\n'
        class Provider(_Stream):
            def __init__(self, case):
                self.case = case
                self.received = asyncio.Event()

            async def __aiter__(self):
                yield complete
                self.received.set()
                if self.case == "conflict":
                    yield failed
                else:
                    await asyncio.Event().wait()

        for case in ("cancel", "conflict", "timeout"):
            with self.subTest(case=case):
                database = _Database()
                activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")
                request = httpx.Request(
                    "POST", "http://gateway/v1/responses", json={"model": "model", "stream": True},
                    extensions={"taskonaut_route": SimpleNamespace(
                        included_only=True, model="model", alias="test", protocol="responses")},
                )
                capture = UsageCapture(activity, "attempt", request)
                capture.headers(httpx.Response(200, headers={
                    "content-type": "text/event-stream", "x-inference-billing": "included-only",
                    "x-litellm-model-id": "model",
                }))
                capture.persist = AsyncMock()
                provider = Provider(case)
                stream = ObservedStream(provider, capture)
                pending = asyncio.create_task(anext(aiter(stream)))
                await asyncio.wait_for(provider.received.wait(), 1)
                if case == "cancel":
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                elif case == "timeout":
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(pending, 0.01)
                else:
                    with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                        await pending
                await stream.aclose()
                self.assertIsNone(capture.values.get("cost_source"))
                if case != "conflict":
                    self.assertFalse(capture.exhausted)

    async def test_responses_completion_and_done_chunk_boundaries(self):
        database = _Database()
        database.tracer = SafeTracer(trace.get_tracer("test"))

        def frame(value):
            return b"data: " + json.dumps(value).encode() + b"\n\n"

        completed = frame({"type": "response.completed", "response": {
            "status": "completed", "usage": {"input_tokens": 2, "output_tokens": 3},
        }})
        failed = frame({"type": "response.failed", "response": {"status": "failed"}})
        incomplete = frame({"type": "response.incomplete", "response": {"status": "incomplete"}})
        error = frame({"type": "error", "error": {"message": "failed"}})
        inconsistent = frame({"type": "response.completed", "response": {
            "status": "completed", "error": {"message": "failed"},
        }})
        wrong_object = frame({"type": "response.completed", "response": {
            "status": "completed", "object": "other",
        }})
        wrong_status = frame({"type": "response.completed", "response": {"status": "failed"}})
        done = b"data: [DONE]\n\n"
        cases = (
            (completed + done, True), (completed, True),
            (done, False), (done + completed, False), (failed + completed + done, False),
            (completed + failed + done, False), (incomplete + completed + done, False),
            (error + completed + done, False), (inconsistent + done, False),
            (wrong_object + done, False), (wrong_status + done, False),
            (completed + b"data: {invalid}\n\n", False),
            (completed + b'data: {"type":"response.failed"', False),
            (b'data: {"type":"response.reasoning_summary_text.delta","delta":"partial"}\n\n', False),
        )
        for remote in (False, True):
            database.product_inference = (
                SimpleNamespace(remote=True, proxy_request=lambda request, _capture: request) if remote else None
            )
            for content, succeeds in cases:
                for split in (False, True):
                    with self.subTest(remote=remote, content=content, split=split):
                        class Chunks(httpx.AsyncByteStream):
                            def __init__(self, value, fragmented):
                                self.value, self.fragmented = value, fragmented

                            async def __aiter__(self):
                                chunks = ((self.value[index:index + 1] for index in range(len(self.value)))
                                          if self.fragmented else (self.value,))
                                for chunk in chunks:
                                    yield chunk

                        async def respond(request, content=content, split=split):
                            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                                  stream=Chunks(content, split))

                        transport = InferenceUsageTransport(httpx.MockTransport(respond))
                        activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")
                        with INFERENCE_ACTIVITY.set(activity):
                            with patch.object(UsageCapture, "persist", new_callable=AsyncMock):
                                async with httpx.AsyncClient(transport=transport) as client:
                                    if succeeds:
                                        response = await client.post("http://gateway/v1/responses", json={
                                            "model": "test", "stream": True,
                                        })
                                        self.assertEqual(response.content, content)
                                    else:
                                        with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                                            await client.post("http://gateway/v1/responses", json={
                                                "model": "test", "stream": True,
                                            })

    async def test_complete_reasoning_only_response_retains_sdk_validation_retry(self):
        from openai import AsyncOpenAI
        from pydantic_ai import Agent
        from pydantic_ai.models.openai import OpenAIResponsesModel
        from pydantic_ai.providers.openai import OpenAIProvider

        database = _Database()
        database.tracer = SafeTracer(trace.get_tracer("test"))
        activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")
        requests = []
        events = [
            {"type": "response.reasoning_summary_text.delta", "sequence_number": 1, "item_id": "reasoning",
             "output_index": 0, "summary_index": 0, "delta": "thinking"},
            {"type": "response.completed", "sequence_number": 2,
             "response": {"id": "r", "object": "response", "status": "completed", "error": None, "output": []}},
        ]
        body = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)

        async def respond(request):
            requests.append(request)
            if len(requests) > 1:
                raise RuntimeError("validation retry reached")
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  stream=httpx.ByteStream(body))

        client = AsyncOpenAI(api_key="test", base_url="http://gateway.example/v1", max_retries=0,
                             http_client=httpx.AsyncClient(transport=InferenceUsageTransport(httpx.MockTransport(respond))))
        agent = Agent(OpenAIResponsesModel("test", provider=OpenAIProvider(openai_client=client)),
                      output_type=dict[str, str])

        async def drain_events(_ctx, stream):
            async for _ in stream:
                pass

        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with patch.object(UsageCapture, "persist", new_callable=AsyncMock), \
                    self.assertRaisesRegex(RuntimeError, "validation retry reached"):
                await agent.run("test", event_stream_handler=drain_events)
            self.assertEqual(len(requests), 2)
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await client.close()

    async def test_partial_tool_call_cannot_run_or_trigger_validation_retry(self):
        from openai import AsyncOpenAI
        from pydantic_ai import Agent
        from pydantic_ai.models.openai import OpenAIResponsesModel
        from pydantic_ai.providers.openai import OpenAIProvider

        database = _Database()
        database.tracer = SafeTracer(trace.get_tracer("test"))
        database.product_inference = SimpleNamespace(remote=True, proxy_request=lambda request, _capture: request)
        activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")
        requests, calls = [], []
        events = [
            {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0,
             "item": {"type": "function_call", "id": "item", "call_id": "call", "name": "do_work",
                      "arguments": "", "status": "in_progress"}},
            {"type": "response.function_call_arguments.delta", "sequence_number": 2, "item_id": "item",
             "output_index": 0, "delta": "{}"},
        ]
        bodies = [
            b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events),
            (b'data: {"type":"response.reasoning_summary_text.delta","sequence_number":1,'
             b'"item_id":"reasoning","output_index":0,"summary_index":0,"delta":"thinking"}\n\n'),
        ]
        body = b""

        async def respond(request):
            requests.append(request)
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                  stream=httpx.ByteStream(body))

        client = AsyncOpenAI(api_key="test", base_url="http://gateway.example/v1", max_retries=0,
                             http_client=httpx.AsyncClient(transport=InferenceUsageTransport(httpx.MockTransport(respond))))
        agent = Agent(OpenAIResponsesModel("test", provider=OpenAIProvider(openai_client=client)))

        @agent.tool_plain
        def do_work():
            calls.append(True)
            return "done"

        async def drain_events(_ctx, stream):
            async for _ in stream:
                pass

        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with patch.object(UsageCapture, "persist", new_callable=AsyncMock) as persist:
                for body in bodies:
                    requests.clear()
                    with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                        await agent.run("test", event_stream_handler=drain_events)
                    self.assertEqual(len(requests), 1)
                persist.assert_not_awaited()
            self.assertEqual(calls, [])
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await client.close()

    async def test_responses_sdk_rejects_truncated_stream_before_consuming_partial_output(self):
        from openai import AsyncOpenAI

        database = _Database()
        database.tracer = SafeTracer(trace.get_tracer("test"))
        activity = InferenceActivity(database, RunScope("session", "turn", "actor", "test"), "activity")
        partial = b'data: {"type":"response.output_text.delta","sequence_number":1,"delta":"partial","item_id":"i","output_index":0,"content_index":0}\n\n'
        complete = (b'data: {"type":"response.completed","sequence_number":2,"response":'
                    b'{"id":"r","status":"completed","error":null,"output":[]}}\n\n')

        for suffix, succeeds in ((b"", False), (b"data: [DONE]\n\n", False),
                                 (complete + b"data: [DONE]\n\n", True)):
            with self.subTest(suffix=suffix):
                async def respond(request, suffix=suffix):
                    return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                          stream=httpx.ByteStream(partial + suffix))

                transport = InferenceUsageTransport(httpx.MockTransport(respond))
                client = AsyncOpenAI(api_key="test", base_url="http://gateway.example/v1", max_retries=0,
                                     http_client=httpx.AsyncClient(transport=transport))
                token = INFERENCE_ACTIVITY.set(activity)
                try:
                    with patch.object(UsageCapture, "persist", new_callable=AsyncMock):
                        stream = await client.responses.create(model="test", input="test", stream=True)
                        events = []
                        if succeeds:
                            async for event in stream:
                                events.append(event)
                            self.assertEqual(len(events), 2)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                                async for event in stream:
                                    events.append(event)
                            self.assertEqual(len(events), 1 if not suffix else 0)
                finally:
                    INFERENCE_ACTIVITY.reset(token)
                    await client.close()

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

    async def test_buffered_fragments_do_not_schedule_waits_or_bypass_revocation(self):
        fragment = b"x" * 8192

        class Backlog(_Stream):
            async def __aiter__(self):
                yield b"first"
                for _ in range(10):
                    yield fragment

        database = _Database()
        capture = _capture(database, "pending")
        capture.graph_output = ("output", "fingerprint", 100_000)
        stream = ObservedStream(Backlog(), capture)
        iterator = aiter(stream)
        with patch("taskonaut.inference_usage.asyncio.wait", wraps=asyncio.wait) as wait:
            self.assertEqual(await anext(iterator), b"first")
            self.assertEqual(stream.output_size, 5)
            self.assertEqual(await anext(iterator), fragment * 8)
            wait.assert_not_awaited()
        database.authorize_scope.side_effect = PermissionError("revoked")
        with self.assertRaisesRegex(PermissionError, "revoked"):
            await anext(iterator)
        self.assertEqual(stream._authorization_checks, 3)
        self.assertEqual(stream._interruption, "authorization_denied")
        capture.finish.assert_awaited_once_with(exhausted=False)
        receipt = database.graphs.settle_output.await_args.kwargs
        self.assertEqual(receipt["actual_bytes"], 5 + len(fragment) * 10)
        self.assertEqual(receipt["result_digest"], hashlib.sha256(b"first" + fragment * 10).hexdigest())

    async def test_backlog_allows_cancellation_before_another_delivery(self):
        class Backlog(_Stream):
            async def __aiter__(self):
                yield b"first"
                for _ in range(4096):
                    yield b"x"

        database = _Database()
        capture = _capture(database, "pending")
        capture.graph_output = ("output", "fingerprint", 8192)
        stream = ObservedStream(Backlog(), capture)
        iterator = aiter(stream)
        self.assertEqual(await anext(iterator), b"first")
        pending = asyncio.create_task(anext(iterator))
        asyncio.get_running_loop().call_soon(pending.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(stream._authorization_checks, 1)
        self.assertGreater(stream.output_size, 5)
        self.assertLess(stream.output_size, 4101)
        capture.finish.assert_awaited_once_with(exhausted=False)
        self.assertEqual(database.graphs.settle_output.await_args.kwargs["actual_bytes"], stream.output_size)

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
                        authorization_ns=5, authorization_checks=1, interruption=None,
                    )

    async def test_transport_failure_and_cancellation_keep_distinct_content_free_evidence(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                waiting = asyncio.Event()

                class Broken(_Stream):
                    async def __aiter__(self, cancel=cancel, waiting=waiting):
                        yield b"abc"
                        waiting.set()
                        if cancel:
                            await asyncio.Event().wait()
                        raise httpx.RemoteProtocolError("private provider response")

                capture = _capture(_Database(), "pending")
                capture.activity.scope.turn_id = "turn"
                capture.admission = SimpleNamespace(id="attempt", close=AsyncMock())
                stream = ObservedStream(Broken(), capture)
                iterator = aiter(stream)
                with patch("taskonaut.inference_usage.log_event") as log:
                    self.assertEqual(await anext(iterator), b"abc")
                    read = asyncio.create_task(anext(iterator))
                    await asyncio.wait_for(waiting.wait(), 1)
                    if cancel:
                        read.cancel()
                    with self.assertRaises(asyncio.CancelledError if cancel else httpx.RemoteProtocolError):
                        await read
                    fields = log.call_args.kwargs
                    self.assertEqual(fields["boundary"], "interrupted")
                    self.assertEqual(fields["interruption"], "cancelled" if cancel else "upstream_transport")
                    self.assertEqual(fields["authorization_checks"], 1)
                    self.assertNotIn("private provider response", str(fields))
                    capture.finish.assert_awaited_once_with(exhausted=False)
                    await stream.aclose()
                    log.assert_called_once()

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

    async def test_foreground_dispatch_is_recorded_only_after_gateway_verification(self):
        from taskonaut.product_inference import InferenceAdmissionError

        database = _Database()
        database.tracer = SafeTracer(trace.get_tracer("test"))
        scope = RunScope("session", "turn", "actor", "test")
        observed = []

        async def verify(_scope):
            observed.append("verify")
            if observed.count("verify") == 1:
                raise InferenceAdmissionError("Catalog unavailable")

        async def respond(request):
            observed.append("transport")
            return httpx.Response(200, request=request, stream=httpx.ByteStream(b"{}"))

        database.product_inference = SimpleNamespace(remote=False, admit=AsyncMock(), verify_gateway_model=verify)
        transport = InferenceUsageTransport(httpx.MockTransport(respond))
        self.addAsyncCleanup(transport.aclose)
        request = httpx.Request("POST", "http://gateway.example/v1/responses", json={"model": "test"})
        first = InferenceActivity(database, scope, "first", foreground=True)
        second = InferenceActivity(database, scope, "second", foreground=True)
        with (
            patch.object(UsageCapture, "persist", new_callable=AsyncMock),
            patch("taskonaut.performance.record_dispatch", side_effect=lambda *_: observed.append("dispatch")) as record,
        ):
            with INFERENCE_ACTIVITY.set(first), self.assertRaises(InferenceAdmissionError):
                await transport.handle_async_request(request)
            self.assertEqual(observed, ["verify"])
            with INFERENCE_ACTIVITY.set(second):
                response = await transport.handle_async_request(request)
                await response.aread()
                await response.aclose()
            self.assertEqual(observed, ["verify", "verify", "dispatch", "transport"])
            record.assert_called_once()
            self.assertEqual(json.loads(record.call_args.args[1]["content"])["attempt_id"], second.latest.values["id"])

    async def test_failed_dispatch_releases_the_whole_hold_with_zero_bytes(self):
        database = _Database()
        capture = _capture(database, "pending")
        activity = SimpleNamespace(
            database=database, scope=SimpleNamespace(graph=None, model="test"),
            capture=lambda _request: capture, foreground=False, fallback=None,
        )
        transport = InferenceUsageTransport(_RefusingTransport())
        request = httpx.Request("POST", "http://gateway.example/v1/responses", content=b'{"model":"test"}')
        with INFERENCE_ACTIVITY.set(activity):
            with self.assertRaises(httpx.ConnectError):
                await transport.handle_async_request(request)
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
