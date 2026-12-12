"""Keep native event delivery bounded by the viewer's current authority."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import anyio
from fastapi import HTTPException

from .product_identity import ProductAuthorityBusy
from .product_machine import MachineOutputDenied
from .telemetry import record_stream_authority_cleanup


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
