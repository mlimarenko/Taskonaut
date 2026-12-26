"""Keep native event delivery bounded by the viewer's current authority."""

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import anyio
from fastapi import HTTPException

from .product_identity import ProductAuthorityBusy
from .product_machine import MachineOutputDenied
from .telemetry import record_stream_authority_cleanup


class _WorkflowChannel:
    """One shared upstream Temporal event stream fanned out to any number of SSE viewers."""

    def __init__(self, *, max_events: int = 4096, idle_grace: float = 30.0):
        self.events: deque[tuple[int, Any]] = deque(maxlen=max_events)
        self.next_offset = 0
        self.finished = False
        self.errored = False
        self.subscribers = 0
        self.idle_grace = idle_grace
        self.cond = asyncio.Condition()
        self.task: asyncio.Task[None] | None = None
        self.idle_task: asyncio.Task[None] | None = None


class WorkflowEventHub:
    """Deduplicate live workflow stream readers to at most one upstream poll per workflow.

    Prevents multiple tabs or rapid EventSource reconnects from exhausting Temporal's
    concurrent in-flight workflow update limit while preserving per-viewer redaction
    and authorization checks in ``authorized_events``.
    """

    def __init__(self, *, max_events: int = 4096, idle_grace: float = 30.0):
        self._max_events = max_events
        self._idle_grace = idle_grace
        self._channels: dict[tuple[str, str], _WorkflowChannel] = {}
        self._closed = False

    def active_count(self) -> int:
        return len(self._channels)

    def _stream_channel(
        self,
        key: tuple[str, str],
        from_offset: int,
        opener: Callable[[int], AbstractAsyncContextManager[Any]],
        *,
        is_finished: Callable[[Any], bool],
        transform: Callable[[Any], Any | None],
    ) -> _WorkflowChannel:
        channel = self._channels.get(key)
        if channel is None or (channel.finished and (not channel.events or from_offset >= channel.next_offset)):
            channel = _WorkflowChannel(max_events=self._max_events, idle_grace=self._idle_grace)
            self._channels[key] = channel
            channel.task = asyncio.create_task(
                self._pump(key, channel, opener, is_finished=is_finished, transform=transform),
            )
        elif channel.idle_task is not None:
            channel.idle_task.cancel()
            channel.idle_task = None
        return channel

    async def _wait_batch(self, channel: _WorkflowChannel, cursor: int):
        async with channel.cond:
            while True:
                if channel.events:
                    batch = [pair for pair in channel.events if pair[0] >= cursor]
                    if batch:
                        return batch, None
                if channel.finished:
                    return [], "refresh" if channel.errored else "done"
                await channel.cond.wait()

    async def subscribe(
        self,
        key: tuple[str, str],
        from_offset: int,
        opener: Callable[[int], AbstractAsyncContextManager[Any]],
        *,
        is_finished: Callable[[Any], bool],
        transform: Callable[[Any], Any | None],
    ) -> AsyncIterator[tuple[int, Any] | str]:
        """Yield ``(offset, item)`` pairs or ``"refresh"`` when the upstream ended with an error."""
        if self._closed:
            return
        channel = self._stream_channel(
            key, from_offset, opener, is_finished=is_finished, transform=transform,
        )
        channel.subscribers += 1
        cursor = max(0, from_offset)
        try:
            while True:
                batch, terminal = await self._wait_batch(channel, cursor)
                if terminal == "refresh":
                    yield "refresh"
                    return
                if terminal == "done":
                    return
                for offset, item in batch:
                    cursor = offset + 1
                    yield offset, item
        finally:
            channel.subscribers -= 1
            if channel.subscribers <= 0 and not channel.finished and channel.idle_task is None:
                channel.idle_task = asyncio.create_task(self._expire_idle(key, channel))

    async def _pump_events(
        self,
        channel: _WorkflowChannel,
        next_offset: int,
        native,
        *,
        is_finished: Callable[[Any], bool],
        transform: Callable[[Any], Any | None],
    ) -> tuple[int, bool]:
        done = False
        async for event in native:
            event_offset = native.offset
            next_offset = event_offset + 1
            if is_finished(event):
                done = True
            item = transform(event)
            async with channel.cond:
                channel.next_offset = next_offset
                if item is not None:
                    channel.events.append((event_offset, item))
                    channel.cond.notify_all()
        return next_offset, done

    async def _pump(
        self,
        key: tuple[str, str],
        channel: _WorkflowChannel,
        opener: Callable[[int], AbstractAsyncContextManager[Any]],
        *,
        is_finished: Callable[[Any], bool],
        transform: Callable[[Any], Any | None],
    ) -> None:
        next_offset = 0
        done = False
        try:
            while not done and not self._closed:
                previous_offset = next_offset
                async with opener(next_offset) as native:
                    next_offset, done = await self._pump_events(
                        channel, next_offset, native, is_finished=is_finished, transform=transform,
                    )
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
                if next_offset == previous_offset:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the stream ends errored for any upstream failure
            channel.errored = True
        finally:
            channel.finished = True
            if self._channels.get(key) is channel:
                self._channels.pop(key, None)
            async with channel.cond:
                channel.cond.notify_all()

    async def _expire_idle(self, key: tuple[str, str], channel: _WorkflowChannel) -> None:
        await asyncio.sleep(channel.idle_grace)
        if channel.subscribers <= 0 and not channel.finished:
            if self._channels.get(key) is channel:
                self._channels.pop(key, None)
            if channel.task is not None and not channel.task.done():
                channel.task.cancel()

    async def close(self) -> None:
        self._closed = True
        channels = list(self._channels.values())
        self._channels.clear()
        tasks: list[asyncio.Task[Any]] = []
        for channel in channels:
            if channel.idle_task is not None:
                channel.idle_task.cancel()
                tasks.append(channel.idle_task)
            if channel.task is not None:
                channel.task.cancel()
                tasks.append(channel.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def authorized_events(
    source: AsyncIterator[str],
    authorize: Callable[[], Awaitable[None]],
    disconnected: Callable[[], Awaitable[bool]],
    *,
    interval: float = 2,
    reconnect: asyncio.Event | None = None,
) -> AsyncIterator[str]:
    """Check even an idle stream and settle its owned work before exit."""
    pending: asyncio.Task[str] | None = None
    checking: asyncio.Task[None] | None = None
    authorizing = False
    stopping = asyncio.create_task(reconnect.wait()) if reconnect is not None else None

    async def pull() -> str:
        return await anext(source)

    async def check() -> None:
        nonlocal authorizing
        authorizing = True
        try:
            await authorize()
        finally:
            authorizing = False

    async def recheck() -> None:
        nonlocal checking
        # Give the database check one cancellation, not repeated cancellation
        # from the ASGI scope while SQLAlchemy is closing the connection.
        checking = asyncio.create_task(check())
        await asyncio.shield(checking)
        checking = None

    try:
        await recheck()
        while not await disconnected():
            if reconnect is not None and reconnect.is_set():
                # No id, finished, refresh or revocation event: EventSource
                # reconnects with the last delivered ID and keeps saved UI state.
                yield "retry: 250\n\n"
                return
            if pending is None:
                pending = asyncio.create_task(pull())
            waiting = {pending, stopping} if stopping is not None else {pending}
            done, _ = await asyncio.wait(waiting, timeout=interval, return_when=asyncio.FIRST_COMPLETED)
            if stopping is not None and stopping in done:
                yield "retry: 250\n\n"
                return
            # Recheck after every wait, including idle intervals, and immediately
            # before delivery. The preceding event's check need not be repeated.
            await recheck()
            if not done:
                yield ": keepalive\n\n"
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield item
    except (HTTPException, ProductAuthorityBusy) as error:
        if isinstance(error, MachineOutputDenied) or (isinstance(error, HTTPException) and error.status_code == 404):
            yield 'event: conversation_revoked\ndata: {}\n\n'
        elif isinstance(error, HTTPException) and error.status_code in {401, 403}:
            yield 'event: access_revoked\ndata: {}\n\n'
        else:
            yield 'event: refresh\ndata: {}\n\n'
    finally:
        # A disconnected ASGI client cancels the enclosing task group. Its
        # cancellation must not interrupt cleanup of the work this stream owns.
        interrupted = authorizing
        with anyio.CancelScope(shield=True):
            tasks: list[Awaitable[object]] = []
            for task in (stopping, pending, checking):
                if task is not None:
                    task.cancel()
                    tasks.append(task)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            close = getattr(source, "aclose", None)
            if close is not None:
                await close()
            if interrupted and checking is not None and checking.cancelled():
                record_stream_authority_cleanup()
