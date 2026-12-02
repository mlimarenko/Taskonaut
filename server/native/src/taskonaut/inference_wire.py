"""One wire contract for text-only Responses requests and finite output ceilings.

Both the finite qualification policy and the standing product budget validate the
same physical request. Keeping the shared checks here prevents a route from
gaining an unchecked dialect simply because another admission mode owns it.
"""

from __future__ import annotations

import hashlib
from typing import Any

TEXT_PART_TYPES = frozenset({
    "message", "input_text", "output_text", "text", "function_call",
    "function_call_output", "reasoning", "summary_text", "refusal",
})
# Request fields that either select another model path or bypass the admitted
# ceiling. They are refused instead of being silently overridden.
FORBIDDEN_FIELDS = (
    "max_tokens", "max_completion_tokens", "reasoning_effort", "web_search_options",
    "audio", "modalities", "prediction", "fallbacks",
)


def wire_user_id(actor_id: str) -> str:
    """Stable pseudonymous provider attribution for one full native actor identity.

    OpenAI caps the ``user`` field at 64 ASCII characters, while native actor IDs
    (for example ``oidc:<64 hex>``) are longer. The digest keeps the wire field
    stable and distinct per full native identity without exposing it, and never
    replaces the native actor, admission row or correlation keys.
    """
    return hashlib.sha256(actor_id.encode("utf-8")).hexdigest()


def validate_wire_user(body: dict[str, Any], actor_id: str) -> None:
    """Refuse a wire ``user`` that does not belong to the admitted native actor."""
    if "user" in body and body["user"] != wire_user_id(actor_id):
        raise ValueError("The request user does not match the admitted native actor.")


def validate_text_input(value: Any) -> None:
    if isinstance(value, dict):
        kind = value.get("type")
        if kind is not None and kind not in TEXT_PART_TYPES:
            raise ValueError("Only text model input is permitted.")
        for child in value.values():
            validate_text_input(child)
    elif isinstance(value, list):
        for child in value:
            validate_text_input(child)


def validate_wire(body: dict[str, Any], *, output_limit: int) -> None:
    """Refuse an unbounded, non-text or alternate-model request before dispatch."""
    output = body.get("max_output_tokens")
    if type(output) is not int or not 1 <= output <= output_limit:
        raise ValueError("The request must state a bounded max_output_tokens.")
    if body.get("thinking") not in (None, {"type": "disabled"}):
        raise ValueError("Extended thinking is not admitted.")
    if body.get("background") is True:
        raise ValueError("Background responses are not admitted.")
    if "n" in body and (type(body["n"]) is not int or body["n"] != 1):
        raise ValueError("Only one response may be requested.")
    if any(name in body for name in FORBIDDEN_FIELDS):
        raise ValueError("The request selects an unadmitted model option.")
    tools = body.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
    ):
        raise ValueError("Only native function tools are permitted.")
    validate_text_input(body.get("input"))
