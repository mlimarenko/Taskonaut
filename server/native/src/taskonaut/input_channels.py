"""Chat input channels this installation is configured to accept a message from.

Each adapter owns its readiness check; this module only orders the answer and
never inspects a specific sender. A provider that cannot read its settings fails
the catalog instead of being reported as absent.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .runtime import Runtime


InputChannel = Literal["web", "slack"]


async def _slack(runtime: Runtime) -> bool:
    product = getattr(runtime, "product_slack", None)
    if product is None:
        from .slack import ingress_ready
        return ingress_ready(runtime)
    from app.db import database
    return await database(product.ingress_ready)


# Registered adapters, in display order after web. Adding one is a row here, not
# a plugin layer: its own module answers whether the installation would use it.
PROVIDERS: tuple[tuple[InputChannel, Callable[[Runtime], Awaitable[bool]]], ...] = (
    ("slack", _slack),
)


async def channels(runtime: Runtime) -> list[InputChannel]:
    """``web`` first, then every registered adapter that reports itself ready."""
    found: list[InputChannel] = ["web"]
    for provider, ready in PROVIDERS:
        if await ready(runtime):
            found.append(provider)
    return found
