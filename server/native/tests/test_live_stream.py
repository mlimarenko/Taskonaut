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
