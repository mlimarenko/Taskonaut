"""Best-effort OTLP/HTTP export of the product's structured log records.

Export is opt-in through the standard OpenTelemetry variables:
``OTEL_LOGS_EXPORTER=otlp`` and either ``OTEL_EXPORTER_OTLP_LOGS_ENDPOINT``
or a base ``OTEL_EXPORTER_OTLP_ENDPOINT``. The endpoint must be the exact
``/v1/logs`` URL; external origins require HTTPS, an in-cluster ``.svc``
collector may use HTTP. A missing, malformed or unsupported configuration
leaves stdout logging unchanged and exports nothing.

The handler reuses the production JSON formatter and redaction filter. Only
product records (``taskonaut`` and ``uvicorn`` loggers) reach the exporter, so
transport diagnostics cannot feed back into the log pipeline.
"""

import logging
import os
import threading
from urllib.parse import urlsplit

from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.instrumentation.log_utils import std_to_otel
from opentelemetry.logs import LogRecord
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource

from .lens import LensSession
from .structured_logging import (
    JsonFormatter,
    RedactionFilter,
    _span_ids,
    redact_text,
    redact_value,
    request_id,
    resource_attributes,
)

_REQUEST_BYTES = 256 * 1024
_QUEUE_SIZE = 256
_BATCH_SIZE = 64
_SCHEDULE_MILLIS = 500

_LOCK = threading.Lock()
_PROVIDER: LoggerProvider | None = None
_HANDLER: logging.Handler | None = None
_ENDPOINT: str | None = None


def _cluster_host(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".svc") or ".svc." in host


def configured_endpoint(environment: dict[str, str] | None = None) -> str | None:
    values = os.environ if environment is None else environment
    if values.get("OTEL_LOGS_EXPORTER", "").strip().lower() != "otlp":
        return None
    endpoint = values.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "").strip()
    if not endpoint:
        base = values.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if not base:
            return None
        endpoint = base.rstrip("/") + "/v1/logs"
    try:
        parsed = urlsplit(endpoint)
    except ValueError:
        return None
    host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != "/v1/logs"
    ):
        return None
    if parsed.scheme == "http" and not _cluster_host(host):
        return None
    return endpoint


def _resource(environment: dict[str, str] | None = None) -> Resource:
    return Resource(resource_attributes(environment))


class _ProductRecords(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        return name == "taskonaut" or name.startswith(("taskonaut.", "uvicorn"))


class _OtlpLogHandler(logging.Handler):
    """Translate one bounded product record without ambient exception text."""

    def __init__(self, logger_provider: LoggerProvider):
        super().__init__()
        self.provider = logger_provider

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.provider.get_logger(record.name).emit(self._translate(record))
        except Exception:  # noqa: BLE001 - optional telemetry must not break product requests
            # Export failures must not leak the unfiltered record via handleError.
            return

    def _translate(self, record: logging.LogRecord) -> LogRecord:
        attributes = {}
        fields = getattr(record, "taskonaut_fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                if str(key) == "request_id":
                    continue
                bounded = redact_value(value)
                if bounded is not None:
                    attributes[str(key)] = bounded
        event = getattr(record, "taskonaut_event", None)
        if event is not None:
            attributes["event"] = redact_text(str(event))
        trace_id, span_id = _span_ids()
        if trace_id:
            attributes["trace_id"] = trace_id
        if span_id:
            attributes["span_id"] = span_id
        if request_id.get():
            attributes["request_id"] = request_id.get()
        return LogRecord(
            timestamp=int(record.created * 1_000_000_000),
            severity_number=std_to_otel(record.levelno),
            severity_text=record.levelname,
            body=self.format(record),
            attributes=attributes,
        )


def _build(endpoint: str) -> tuple[LoggerProvider, logging.Handler]:
    exporter = OTLPLogExporter(
        endpoint=endpoint,
        headers={},
        timeout=1.0,
        compression=Compression.NoCompression,
        session=LensSession(endpoint, ""),
        max_request_size=_REQUEST_BYTES,
        meter_provider=NoOpMeterProvider(),
    )
    provider = LoggerProvider(
        resource=_resource(),
        shutdown_on_exit=True,
        meter_provider=NoOpMeterProvider(),
    )
    provider.add_log_record_processor(BatchLogRecordProcessor(
        exporter,
        schedule_delay_millis=_SCHEDULE_MILLIS,
        max_export_batch_size=_BATCH_SIZE,
        max_queue_size=_QUEUE_SIZE,
        meter_provider=NoOpMeterProvider(),
    ))
    handler = _OtlpLogHandler(logger_provider=provider)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(_ProductRecords())
    handler.addFilter(RedactionFilter())
    return provider, handler


def _detach_locked() -> None:
    global _HANDLER
    if _HANDLER is not None:
        logging.getLogger().removeHandler(_HANDLER)
        _HANDLER = None


def configure() -> None:
    """Attach the exporter once; a configuration error leaves export disabled."""
    global _PROVIDER, _HANDLER, _ENDPOINT
    endpoint = configured_endpoint()
    if endpoint is None:
        return
    try:
        with _LOCK:
            root = logging.getLogger()
            if _HANDLER is not None and _ENDPOINT == endpoint:
                if _HANDLER not in root.handlers:
                    root.addHandler(_HANDLER)
                return
            _detach_locked()
            if _PROVIDER is not None:
                _PROVIDER.shutdown()
                _PROVIDER = None
            provider, handler = _build(endpoint)
            _PROVIDER, _HANDLER, _ENDPOINT = provider, handler, endpoint
            root.addHandler(handler)
    except Exception:  # noqa: BLE001 - optional export must never break logging or startup
        return


def shutdown() -> None:
    global _PROVIDER, _ENDPOINT
    with _LOCK:
        _detach_locked()
        if _PROVIDER is not None:
            _PROVIDER.shutdown()
        _PROVIDER = None
        _ENDPOINT = None
