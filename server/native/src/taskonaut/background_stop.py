"""Cooperative shutdown at an operation boundary, retaining in-flight ownership."""

import asyncio


async def _cancel_on(event: asyncio.Event, group: asyncio.TaskGroup) -> None:
    await event.wait()
    group.cancel()


async def pause(seconds: float, stop: asyncio.Event | None = None, *, wake: asyncio.Event | None = None) -> None:
    event = stop if stop is not None else wake
    if event is None:
        await asyncio.sleep(seconds)
        return
    if stop is not None and wake is not None and (stop.is_set() or wake.is_set()):
        await asyncio.sleep(0)
        return
    try:
        async with asyncio.timeout(seconds):
            if stop is None or wake is None:
                await event.wait()
            else:
                # The first signal ends only this group, not the owning loop.
                async with asyncio.TaskGroup() as group:
                    group.create_task(_cancel_on(stop, group))
                    await _cancel_on(wake, group)
    except TimeoutError:
        pass


async def finish[T](task: asyncio.Task[T]) -> T:
    """Drain an owned task before propagating cancellation of its caller."""
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as error:
            if task.cancelled():
                raise
            cancelled = error
        except BaseException as error:
            if cancelled is not None:
                raise cancelled from error
            raise
    if cancelled is not None:
        raise cancelled
    return result
