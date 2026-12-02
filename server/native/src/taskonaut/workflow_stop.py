"""One bounded cancellation call for an admitted stop.

The dispatcher keeps ownership of a stopped turn until Temporal acknowledges or
reports a terminal state, so a lost or refused RPC is reconciled, never retried
as a new admission.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from temporalio.service import RPCError

if TYPE_CHECKING:
    from .runtime import Runtime


async def cancel_stopped(runtime: Runtime, workflow_id: str) -> None:
    try:
        async with asyncio.timeout(2):
            client = await runtime.connect()
            await client.get_workflow_handle(workflow_id).cancel()
    except (RPCError, TimeoutError, RuntimeError, OSError):
        logging.getLogger(__name__).warning(
            "Stop cancellation remains pending for dispatcher reconciliation."
        )
