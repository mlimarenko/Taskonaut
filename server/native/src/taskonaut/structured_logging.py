"""One JSON object per line on stdout for every runtime role.

The envelope is fixed by ``CONTRACT.md``: ``timestamp``, ``level``,
``service.name``, ``release``, ``event``, ``message``, ``trace_id`` and
``span_id``, followed by event-specific fields. Correlation is read from the
current OTel span; this module never creates, mutates or ends spans.

Duplicate events are folded only when the caller opts in with
``deduplicate=True`` (exception storms). The first occurrence is always written
immediately, later identical occurrences only increment an in-memory counter,
and the count is written on the next event after the window as a distinct
``log.repeat`` record carrying ``of_event`` and ``repeat``, so a per-event
dashboard count is never inflated. No timer or lock is held across I/O, so
logging never delays execution.

The installed formatter and redaction filter are attached to the root logger
and to ``uvicorn``/``uvicorn.error``/``uvicorn.access``. Legacy loggers below
``uvicorn.error.taskonaut.*`` propagate into the same JSON handler.
"""

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace

DEDUP_WINDOW_SECONDS = 5.0
MAX_FIELD_CHARS = 2000
MAX_STACK_FRAMES = 40
_FINGERPRINT_FRAMES = 8
SERVICE_NAME_FIELD = "service.name"
SERVICE_VERSION_FIELD = "service.version"

LEVEL_NAMES = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warn",
    logging.ERROR: "error",
    logging.CRITICAL: "fatal",
}
_LEVEL_LOOKUP = {
    "debug": "debug", "info": "info", "warn": "warn", "warning": "warn",
    "error": "error", "critical": "fatal", "fatal": "fatal",
}

_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_SECRET_PAIR = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"authorization|cookie|set-cookie|credential|credentials)\b"
    r"(\s*[=:]\s*)([\"']?)([^\s,;\"'&]+)"
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_URL_QUERY = re.compile(r"(https?://[^\s?#]+)(\?[^\s#]*)")

_RECENT: dict[str, list[Any]] = {}
_RECENT_LOCK = threading.Lock()
_CONFIGURED = False
_CONFIG_LOCK = threading.Lock()
request_id: ContextVar[str] = ContextVar("taskonaut_request_id", default="")


def resource_attributes(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    values = os.environ if environment is None else environment
    def safe(value: str, fallback: str = "") -> str:
        return value if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) else fallback

    attributes = {
        SERVICE_NAME_FIELD: safe(deployment_service(values), "taskonaut"),
        SERVICE_VERSION_FIELD: safe(deployment_release(values), "dev"),
    }
    allowed = {"deployment.environment.name", "host.name", "service.instance.id"}
    for entry in values.get("OTEL_RESOURCE_ATTRIBUTES", "").split(","):
        key, separator, value = entry.partition("=")
        key, value = key.strip(), value.strip()
        if separator and key in allowed and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
            attributes[key] = value
    role = values.get("TASKONAUT_RUNTIME_ROLE", "standalone")
    if role in {"standalone", "api", "coordinator", "worker", "broker"}:
        attributes["taskonaut.role"] = role
    for key, env in (("taskonaut.installation.id", "TASKONAUT_INSTALLATION_ID"),
                     ("deployment.environment.name", "TRACE_ENVIRONMENT")):
        value = safe(values.get(env, ""))
        if value:
            attributes[key] = value
    return attributes


def utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def deployment_release(environment: Mapping[str, str] | None = None) -> str:
    values = os.environ if environment is None else environment
    return values.get("TASKONAUT_BUILD_SHA") or "dev"


def deployment_service(environment: Mapping[str, str] | None = None) -> str:
    values = os.environ if environment is None else environment
    return values.get("OTEL_SERVICE_NAME") or values.get("TASKONAUT_SERVICE_NAME") or "taskonaut"


def _span_ids() -> tuple[str, str]:
    try:
        context = trace.get_current_span().get_span_context()
        if not context.is_valid:
            return "", ""
        return format(context.trace_id, "032x"), format(context.span_id, "016x")
    except Exception:  # noqa: BLE001 - correlation must never break a log line
        return "", ""


def redact_text(value: str) -> str:
    """Remove the credential, identity and URL-query shapes we never emit."""
    value = _BEARER.sub("Bearer [redacted]", value)
    value = _JWT.sub("[redacted-jwt]", value)
    value = _SECRET_PAIR.sub(lambda match: f"{match.group(1)}{match.group(2)}{match.group(3)}[redacted]", value)
    value = _EMAIL.sub("[redacted-email]", value)
    value = _URL_QUERY.sub(lambda match: f"{match.group(1)}?[redacted]", value)
    return value


def _bound(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)[:MAX_FIELD_CHARS]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key)[:100]: _bound(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bound(item) for item in value[:100]]
    return redact_text(str(value))[:MAX_FIELD_CHARS]


def redact_value(value: Any) -> Any:
    return _bound(value)


class RedactionFilter(logging.Filter):
    """Sanitize message arguments and structured fields before formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_value(item) for item in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: redact_value(item) for key, item in record.args.items()}
        fields = getattr(record, "taskonaut_fields", None)
        if isinstance(fields, dict):
            record.taskonaut_fields = {str(key): redact_value(item) for key, item in fields.items()}
        return True


def _stack(exc: BaseException) -> list[str]:
    frames = traceback.extract_tb(exc.__traceback__)[-MAX_STACK_FRAMES:]
    return [f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}" for frame in frames]


def fingerprint(exc: BaseException) -> str:
    """Stable hash of the exception type and its deepest normalized frames."""
    frames = traceback.extract_tb(exc.__traceback__)[-_FINGERPRINT_FRAMES:]
    parts = [type(exc).__name__]
    parts.extend(f"{Path(frame.filename).name}:{frame.name}" for frame in frames)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def exception_evidence(exc: BaseException) -> dict[str, Any]:
    """Bounded failure identity without exception text, arguments or locals."""
    return {
        "exception_type": type(exc).__name__,
        "stack": _stack(exc),
        "fingerprint": fingerprint(exc),
    }


def exception_fields(exc: BaseException) -> dict[str, Any]:
    return {
        "exception_message": redact_text(str(exc))[:500],
        **exception_evidence(exc),
    }


class JsonFormatter(logging.Formatter):
    """Render one bounded JSON object; never append a multi-line traceback."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "taskonaut_event", None) or "log"
        fields: dict[str, Any] = {}
        structured = getattr(record, "taskonaut_fields", None)
        if isinstance(structured, dict):
            fields.update(structured)
        if record.exc_info and not isinstance(getattr(record, "taskonaut_fields", None), dict):
            exception = record.exc_info[1]
            if isinstance(exception, BaseException):
                event = "exception"
                fields.update(exception_fields(exception))
                fields.setdefault("handled", False)
        message = redact_text(record.getMessage())
        trace_id, span_id = _span_ids()
        identity = resource_attributes()
        payload = {
            "timestamp": utc_timestamp(),
            "level": LEVEL_NAMES.get(record.levelno, "info"),
            SERVICE_NAME_FIELD: identity[SERVICE_NAME_FIELD],
            "release": identity[SERVICE_VERSION_FIELD],
            "event": _bound(event),
            "message": message[:MAX_FIELD_CHARS],
            "trace_id": trace_id,
            "span_id": span_id,
        }
        payload.update({key: value for key, value in identity.items()
                        if key not in {SERVICE_NAME_FIELD, SERVICE_VERSION_FIELD}})
        if request_id.get():
            payload["request_id"] = request_id.get()
        payload.update({str(key): _bound(value) for key, value in fields.items()
                        if str(key) not in payload and str(key) != "request_id"})
        try:
            return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
        except Exception:  # noqa: BLE001 - a log record must still produce one line
            return json.dumps({
                "timestamp": utc_timestamp(), "level": "error", SERVICE_NAME_FIELD: identity[SERVICE_NAME_FIELD],
                "release": identity[SERVICE_VERSION_FIELD], "event": "log", "message": "log serialization failed",
                "trace_id": "", "span_id": "",
            }, separators=(",", ":"))


def _emit(level: str, event: str, message: str, fields: dict[str, Any]) -> None:
    logger = logging.getLogger("taskonaut")
    logger.log(getattr(logging, _LEVEL_LOOKUP.get(level, "info").upper(), logging.INFO), message, extra={
        "taskonaut_event": event,
        "taskonaut_fields": fields,
    })


def _flush_expired(now: float) -> None:
    expired: list[tuple[str, str, str, dict[str, Any]]] = []
    for key, (stamp, count, level, event, message, fields) in list(_RECENT.items()):
        if now - stamp < DEDUP_WINDOW_SECONDS:
            continue
        expired.append((level, "log.repeat", message, {
            **fields, "of_event": event, "repeat": count, "deduplicated": True,
        }))
        del _RECENT[key]
    for level, event, message, fields in expired:
        _emit(level, event, message, fields)


def log_event(event: str, message: str, level: str = "info", *, deduplicate: bool = False, **fields: Any) -> None:
    """Write one structured event. Any failure is swallowed by design."""
    try:
        normalized = {str(key): redact_value(value) for key, value in fields.items()}
        if deduplicate:
            key = hashlib.sha256(
                json.dumps([event, normalized], sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            now = time.monotonic()
            with _RECENT_LOCK:
                _flush_expired(now)
                entry = _RECENT.get(key)
                if entry is not None and now - entry[0] < DEDUP_WINDOW_SECONDS:
                    entry[1] += 1
                    return
                _RECENT[key] = [now, 1, level, event, message, normalized]
        _emit(level, event, message, normalized)
    except Exception:  # noqa: BLE001 - telemetry must never change execution
        return


def configure_logging(*, stream: Any = None, force: bool = False, level: int = logging.INFO) -> None:
    """Install the JSON handler once per process; safe to call repeatedly."""
    global _CONFIGURED
    with _CONFIG_LOCK:
        if _CONFIGURED and not force:
            return
        handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
        handler.setFormatter(JsonFormatter())
        handler.addFilter(RedactionFilter())
        root = logging.getLogger()
        root.handlers[:] = [handler]
        root.setLevel(level)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            installed = logging.getLogger(name)
            # Do not attach a second handler: these loggers propagate into the
            # root JSON handler, so one record still yields one line.
            installed.handlers[:] = []
            installed.setLevel(level)
            # Uvicorn's default dictConfig disables propagation; passing
            # log_config=None keeps this setting, so descendant loggers reach us.
            installed.propagate = True
        from . import otlp_logs
        otlp_logs.configure()
        _CONFIGURED = True
