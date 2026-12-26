"""One wire contract for Responses requests and finite output ceilings.

Both the finite qualification policy and the standing product budget validate the
same physical request. Keeping the shared checks here prevents a route from
gaining an unchecked dialect simply because another admission mode owns it.
"""

import base64
import hashlib
from typing import Any

from .inference_routes import DECISION_OUTPUT_CEILING

INVALID_INLINE_IMAGE = "Invalid inline image."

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


class NonTextInputError(ValueError):
    """The protected Responses input contains a non-text part."""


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
            raise NonTextInputError("Only text model input is permitted.")
        for child in value.values():
            validate_text_input(child)
    elif isinstance(value, list):
        for child in value:
            validate_text_input(child)


def _validate_image(part: dict[str, Any]) -> None:
    from .images import MAX_UPLOAD_BYTES, MEDIA_TYPES, image_type

    url = part.get("image_url")
    if (set(part) - {"type", "image_url", "detail"} or part.get("detail", "auto") not in ("auto", "low", "high")
            or not isinstance(url, str) or not url.startswith("data:image/")):
        raise NonTextInputError(INVALID_INLINE_IMAGE)
    header, _, payload = url.partition(",")
    if header not in {f"data:{mime};base64" for mime in MEDIA_TYPES.values()} or len(payload) > 4 * ((MAX_UPLOAD_BYTES + 2) // 3):
        raise NonTextInputError(INVALID_INLINE_IMAGE)
    try:
        raw = base64.b64decode(payload, validate=True)
        if len(raw) > MAX_UPLOAD_BYTES or header != f"data:{image_type(raw)};base64":
            raise ValueError
    except ValueError:
        raise NonTextInputError(INVALID_INLINE_IMAGE) from None


def validate_wire(body: dict[str, Any], *, output_limit: int | None, native_output: int | None = None,
                  allow_images: bool = False) -> None:
    """Allow omission only when the provider's full output is covered."""
    output = body.get("max_output_tokens")
    if "max_output_tokens" in body:
        if (type(output) is not int or output < 1
                or (output_limit is not None and output > output_limit)
                or (native_output is not None and output > native_output)):
            raise ValueError("The request must state a bounded max_output_tokens.")
    elif output_limit is not None or not native_output:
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
    inputs = body.get("input")
    if not allow_images or not isinstance(inputs, list):
        validate_text_input(inputs)
        return
    for message in inputs:
        if not (isinstance(message, dict) and message.get("role") == "user"
                and message.get("type", "message") == "message" and isinstance(message.get("content"), list)):
            validate_text_input(message)
            continue
        validate_text_input({k: v for k, v in message.items() if k != "content"})
        for part in message["content"]:
            if isinstance(part, dict) and part.get("type") == "input_image":
                _validate_image(part)
            else:
                validate_text_input(part)


MAX_DECISION_QUESTIONS = 8
MAX_DECISION_REQUEST_BYTES = 131_072
MAX_DECISION_CHOICES = 64
MAX_DECISION_INSTRUCTIONS_BYTES = 8192
MAX_DECISION_CHOICE_BYTES = 200
MAX_DECISION_DESCRIPTION_BYTES = 500
# LiteLLM forwards these opt-ins to providers that support them. Long context
# and image assets are outside the admitted text-only Decisions contract, so a
# request that carries them is refused before dispatch.
DECISION_FORBIDDEN_HEADER_PREFIX = "typesafe-danger-zone-"
_DECISION_BODY_FIELDS = frozenset({
    "model", "input", "questions", "num_retries", "disable_fallbacks", "safety_identifier",
})
_DECISION_QUESTION_FIELDS = frozenset({"type", "name", "instructions", "choices"})
_DECISION_CHOICE_FIELDS = frozenset({"value", "description"})


def _bounded_text(value: object, *, name: str, max_bytes: int) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"{name} must be nonempty text without NUL.")
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{name} exceeds its byte bound.")
    return value


def validate_decision_headers(headers: Any) -> None:
    """Refuse provider opt-ins that widen the admitted Decisions request."""
    for name in headers:
        if str(name).lower().startswith(DECISION_FORBIDDEN_HEADER_PREFIX):
            raise ValueError("Decisions long context and media opt-ins are not admitted.")


def validate_decision_wire(body: dict[str, Any], *, output_tokens: int | None) -> None:
    """Refuse a Decisions request outside the typed-choice contract or its bound.

    The protocol has no wire token ceiling, so an output-priced caller supplies
    the gateway-key output bound it reserves; a free-output route supplies
    ``None`` and reserves only its documented input ceiling. Only typed choice
    questions are admitted: a graph branch needs one discrete answer, never
    prose.
    """
    if output_tokens is not None and (
        type(output_tokens) is not int or not 1 <= output_tokens <= DECISION_OUTPUT_CEILING
    ):
        raise ValueError("The Decisions output bound must be a positive admitted token count.")
    if not isinstance(body, dict) or set(body) - _DECISION_BODY_FIELDS:
        raise ValueError("The Decisions request selects an unadmitted field.")
    _bounded_text(body.get("model"), name="The Decisions model", max_bytes=200)
    _bounded_text(body.get("input"), name="The Decisions input", max_bytes=MAX_DECISION_REQUEST_BYTES)
    if (
        type(body.get("num_retries")) is not int
        or body["num_retries"] != 0
        or body.get("disable_fallbacks") is not True
    ):
        raise ValueError("Decisions retries and fallbacks are not admitted.")
    if "safety_identifier" in body:
        _bounded_text(body["safety_identifier"], name="The Decisions safety identifier", max_bytes=200)
    questions = body.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_DECISION_QUESTIONS:
        raise ValueError("The Decisions request needs one bounded question list.")
    names: set[str] = set()
    for question in questions:
        if not isinstance(question, dict) or set(question) - _DECISION_QUESTION_FIELDS:
            raise ValueError("The Decisions question has an unadmitted field.")
        if question.get("type") != "choice":
            raise ValueError("Only typed choice questions are admitted.")
        name = _bounded_text(question.get("name"), name="A Decisions question name", max_bytes=64)
        if not name.isascii() or not name.isprintable() or name in names:
            raise ValueError("Decisions question names must be unique printable ASCII.")
        names.add(name)
        # The pinned SDK always serializes `instructions`, but its choice
        # question default is None and becomes an empty string. Absence and an
        # empty value are the standard spelling of "no extra instructions".
        instructions = question.get("instructions", "")
        if not isinstance(instructions, str) or "\x00" in instructions:
            raise ValueError("Decisions question instructions must be text without NUL.")
        if len(instructions.encode("utf-8")) > MAX_DECISION_INSTRUCTIONS_BYTES:
            raise ValueError("Decisions question instructions exceed their byte bound.")
        choices = question.get("choices")
        if not isinstance(choices, list) or not 2 <= len(choices) <= MAX_DECISION_CHOICES:
            raise ValueError("A Decisions choice question needs two to 64 choices.")
        values: set[str] = set()
        for choice in choices:
            if not isinstance(choice, dict) or set(choice) - _DECISION_CHOICE_FIELDS:
                raise ValueError("The Decisions choice has an unadmitted field.")
            value = _bounded_text(choice.get("value"), name="A Decisions choice", max_bytes=MAX_DECISION_CHOICE_BYTES)
            if value in values:
                raise ValueError("Decisions choice values must be unique.")
            values.add(value)
            if "description" in choice:
                _bounded_text(
                    choice["description"], name="A Decisions choice description",
                    max_bytes=MAX_DECISION_DESCRIPTION_BYTES,
                )
