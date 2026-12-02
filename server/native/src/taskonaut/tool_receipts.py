"""Task-local handoff of one native tool receipt between capability hooks.

Capability hooks receive shallow copies of the run context, so assigning
``ctx.metadata`` inside one capability is invisible to the next. The receipt is
a per-call value; a context variable carries it across those copies without
adding a second run store or widening authority.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_RECEIPTS: ContextVar[dict[tuple[str, str], dict[str, Any]] | None] = ContextVar(
    "taskonaut_tool_receipts", default=None,
)


def remember(run_id: str, call_id: str, receipt: dict[str, Any]) -> None:
    if not run_id or not call_id:
        return
    current = _RECEIPTS.get()
    values = dict(current) if current else {}
    values[(run_id, call_id)] = receipt
    _RECEIPTS.set(values)


def take(run_id: str, call_id: str) -> dict[str, Any] | None:
    if not run_id or not call_id:
        return None
    current = _RECEIPTS.get()
    if not current:
        return None
    values = dict(current)
    receipt = values.pop((run_id, call_id), None)
    _RECEIPTS.set(values)
    return receipt
