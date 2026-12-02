"""The remaining time of the current durable activity attempt.

The activity interceptor owns the one deadline of an attempt. Its in-process
consumers, such as a repeated read or a shell wait, read that deadline here
instead of receiving it through SDK calls and signatures they do not own.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

_DEADLINE: ContextVar[float | None] = ContextVar("taskonaut_activity_deadline", default=None)


def remaining() -> float | None:
    """Seconds left in the current attempt, or ``None`` when it has no bound."""
    deadline = _DEADLINE.get()
    if deadline is None:
        return None
    return deadline - asyncio.get_running_loop().time()


@asynccontextmanager
async def attempt(deadline: float | None) -> AsyncIterator[None]:
    """Publish the deadline of the activity attempt that is about to run."""
    token = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)
