import asyncio
import unittest

import anyio
from fastapi import HTTPException
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider

from taskonaut.live_stream import authorized_events
from taskonaut.product_machine import MachineOutputDenied
from taskonaut.telemetry import SafeTracer


async def disconnected() -> bool:
    return False


class EventReader:
    def __init__(self, *, exhausted: bool):
        self.exhausted = exhausted
        self.pulling = asyncio.Event()
        self.finished = asyncio.Event()
        self.closed = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        self.pulling.set()
        try:
            if self.exhausted:
                raise StopAsyncIteration
            await asyncio.Event().wait()
            return ""
        finally:
            self.finished.set()

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed.set()


class LiveStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_asgi_scope_drains_readers_and_authority_check(self):
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                await self.assert_cancel_closes_reader(exhausted)

    async def assert_cancel_closes_reader(self, exhausted: bool):
        source = EventReader(exhausted=exhausted)
        rechecking = asyncio.Event()
        authority_closed = asyncio.Event()
        checks = 0

        async def authorize():
            nonlocal checks
            checks += 1
            if checks == 2:
                rechecking.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    # A second cancellation here interrupts resource cleanup.
                    await anyio.lowlevel.checkpoint()
                    authority_closed.set()

        async def serve():
            async for _ in authorized_events(
                source, authorize, disconnected, reconnect=asyncio.Event(),
            ):
                self.fail("A reader being cancelled should not deliver a frame.")

        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        tracer = SafeTracer(provider.get_tracer(__name__))
        with tracer.start_as_current_span("taskonaut.http.request") as span:
            async with anyio.create_task_group() as group:
                group.start_soon(serve)
                async with asyncio.timeout(1):
                    await (rechecking.wait() if exhausted else source.pulling.wait())
                group.cancel_scope.cancel()

        self.assertTrue(source.finished.is_set())
        self.assertTrue(source.closed.is_set())
        assert isinstance(span.span, ReadableSpan)
        attributes = span.span.attributes or {}
        if exhausted:
            self.assertTrue(authority_closed.is_set())
            self.assertIs(attributes.get("taskonaut.sse.authority_cleanup"), True)
        else:
            self.assertNotIn("taskonaut.sse.authority_cleanup", attributes)

    async def test_authority_is_rechecked_before_a_buffered_event_is_delivered(self):
        closed = asyncio.Event()

        async def source():
            try:
                yield "id: 1\ndata: private\n\n"
            finally:
                closed.set()

        checks = 0

        async def authorize():
            nonlocal checks
            checks += 1
            if checks == 2:
                raise HTTPException(403)

        frames = [event async for event in authorized_events(source(), authorize, disconnected)]
        self.assertEqual(frames, ['event: access_revoked\ndata: {}\n\n'])
        self.assertTrue(closed.is_set())

    async def test_revocation_scope_does_not_depend_on_the_error_message(self):
        for error, event in (
            (HTTPException(404), "conversation_revoked"),
            (MachineOutputDenied(), "conversation_revoked"),
            (HTTPException(401), "access_revoked"),
            (HTTPException(403), "access_revoked"),
            (HTTPException(503), "refresh"),
        ):
            with self.subTest(error=type(error), status=error.status_code):
                source = EventReader(exhausted=False)

                async def deny(reason=error):
                    raise reason

                frames = [frame async for frame in authorized_events(source, deny, disconnected)]
                self.assertEqual(frames, [f"event: {event}\ndata: {{}}\n\n"])
                self.assertFalse(source.pulling.is_set())
                self.assertTrue(source.closed.is_set())

    async def test_reconnect_closes_source_without_advancing_the_cursor(self):
        source = EventReader(exhausted=False)
        reconnect = asyncio.Event()
        reconnect.set()

        async def authorize():
            return None

        frames = [
            event async for event in authorized_events(source, authorize, disconnected, reconnect=reconnect)
        ]
        self.assertEqual(frames, ["retry: 250\n\n"])
        self.assertFalse(source.pulling.is_set())
        self.assertTrue(source.closed.is_set())


class FakeNativeStream:
    def __init__(self, items: list[tuple[int, str]], gate: asyncio.Event | None = None, *, error: Exception | None = None):
        self._items = items
        self._gate = gate
        self._error = error
        self.offset = 0
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for offset, value in self._items:
            if self._gate is not None:
                await self._gate.wait()
            self.offset = offset
            yield value
        if self._error is not None:
            raise self._error


class WorkflowEventHubTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_subscribers_and_reconnects_share_one_upstream_reader(self):
        from taskonaut.live_stream import WorkflowEventHub

        hub = WorkflowEventHub(idle_grace=0.05)
        opens = 0
        gate = asyncio.Event()

        def opener(start: int):
            nonlocal opens
            opens += 1
            return FakeNativeStream([(0, "chunk-0"), (1, "chunk-1"), (2, "done")], gate=gate)

        async def collect(start_offset: int) -> list[tuple[int, str] | str]:
            out = []
            async for item in hub.subscribe(
                ("wf-1", "public"),
                start_offset,
                opener,
                is_finished=lambda e: e == "done",
                transform=lambda e: e,
            ):
                out.append(item)
            return out

        t1 = asyncio.create_task(collect(0))
        t2 = asyncio.create_task(collect(0))
        t3 = asyncio.create_task(collect(1))
        await asyncio.sleep(0.02)
        self.assertEqual(opens, 1)
        gate.set()
        r1, r2, r3 = await asyncio.gather(t1, t2, t3)
        self.assertEqual(opens, 1)
        self.assertEqual(r1, [(0, "chunk-0"), (1, "chunk-1"), (2, "done")])
        self.assertEqual(r2, [(0, "chunk-0"), (1, "chunk-1"), (2, "done")])
        self.assertEqual(r3, [(1, "chunk-1"), (2, "done")])
        self.assertEqual(hub.active_count(), 0)
        await hub.close()

    async def test_upstream_error_broadcasts_refresh_and_evicts_channel(self):
        from taskonaut.live_stream import WorkflowEventHub

        hub = WorkflowEventHub(idle_grace=0.05)

        def opener(_start: int):
            return FakeNativeStream([], error=RuntimeError("ResourceExhausted"))

        items = [
            entry async for entry in hub.subscribe(
                ("wf-err", "public"), 0, opener, is_finished=lambda _e: False, transform=lambda e: e,
            )
        ]
        self.assertEqual(items, ["refresh"])
        self.assertEqual(hub.active_count(), 0)
        await hub.close()

    async def test_hub_close_cancels_active_upstream_reader(self):
        from taskonaut.live_stream import WorkflowEventHub

        hub = WorkflowEventHub(idle_grace=5.0)
        gate = asyncio.Event()
        opened = asyncio.Event()
        stream_ref: list[FakeNativeStream] = []

        def opener(_start: int):
            opened.set()
            s = FakeNativeStream([(0, "never")], gate=gate)
            stream_ref.append(s)
            return s

        async def consume():
            return [
                entry async for entry in hub.subscribe(
                    ("wf-close", "public"), 0, opener, is_finished=lambda _e: False, transform=lambda e: e,
                )
            ]

        task = asyncio.create_task(consume())
        await asyncio.wait_for(opened.wait(), timeout=2)
        await hub.close()
        res = await asyncio.wait_for(task, timeout=2)
        self.assertEqual(res, [])
        self.assertTrue(stream_ref[0].closed)

    async def test_idle_expiry_task_propagates_cancellation(self):
        from taskonaut.live_stream import WorkflowEventHub, _WorkflowChannel

        hub = WorkflowEventHub(idle_grace=60.0)
        channel = _WorkflowChannel(idle_grace=60.0)
        task = asyncio.create_task(hub._expire_idle(("wf-idle", "public"), channel))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(task.cancelled())
