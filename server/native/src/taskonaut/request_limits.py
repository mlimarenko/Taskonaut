"""Remove request-count caps without changing other native usage controls."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability

from .contracts import RunScope

if TYPE_CHECKING:
    from .settings import Settings

class UnlimitedModelRequests(AbstractCapability[RunScope]):
    def __init__(self, settings: Settings):
        self.settings = settings

    async def for_run(self, ctx: RunContext[RunScope]) -> AbstractCapability[RunScope]:
        # Coder's self-delegations do not pass the parent's UsageLimits to the
        # pinned SDK. for_run runs after its default limits are resolved and
        # receives the same limits object used by the agent graph.
        if ctx.usage_limits is not None:
            policy = self.settings.inference_acceptance
            ctx.usage_limits.request_limit = policy.request_limit if policy else None
        return self
