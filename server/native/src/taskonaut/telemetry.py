"""Content-free host correlation using a Runtime-owned or installation tracer.

No provider, exporter, endpoint or application accounting is configured here.
Telemetry failures are deliberately isolated from execution and its retry policy.
Log fields and the HTTP server span reuse the same tracer, so a request, its
Temporal workflow, activities and tool/inference attempts share one trace.
Structured events are written through :mod:`taskonaut.structured_logging`, which
owns the process log handlers and the JSON envelope.
"""

import asyncio
import hashlib
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, Never
from uuid import uuid4

from app.connector_errors import ConnectorError
from opentelemetry import context, trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.requests import ClientDisconnect
from temporalio import workflow
from temporalio.contrib.opentelemetry import TracingInterceptor, TracingWorkflowInboundInterceptor
from temporalio.contrib.opentelemetry.workflow import completed_span
from temporalio.converter import DefaultPayloadConverter
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from .structured_logging import fingerprint, log_event, request_id

HTTP_REQUEST_SPAN = "taskonaut.http.request"
HTTP_ROUTE_ATTRIBUTE = "http.route"
HTTP_STATUS_ATTRIBUTE = "http.response.status_code"
NAMES = frozenset({
    HTTP_REQUEST_SPAN, "taskonaut.model.attempt", "taskonaut.tool.call", "taskonaut.tool.attempt",
    "taskonaut.inference.admission", "taskonaut.inference.attempt", "taskonaut.artifact.committed", "taskonaut.browser.command",
    "taskonaut.graph.visit", "taskonaut.temporal.workflow_start",
    "taskonaut.history.actor", "taskonaut.history.authority", "taskonaut.history.native",
    "taskonaut.history.legacy", "taskonaut.history.recheck",
    "taskonaut.connector.authorize", "taskonaut.connector.request",
})
TEMPORAL_NAMES = frozenset({
    "StartWorkflow", "SignalWithStartWorkflow", "QueryWorkflow", "SignalWorkflow", "UpdateWorkflow",
    "RunWorkflow", "CompleteWorkflow", "RunActivity", "StartActivity", "StartChildWorkflow",
    "SignalChildWorkflow", "SignalExternalWorkflow", "ContinueAsNew", "HandleSignal", "HandleUpdate",
    "ValidateUpdate",
})
ATTRIBUTES = frozenset({
    "taskonaut.session.id", "taskonaut.turn.id", "taskonaut.root_run.id", "taskonaut.call.id",
    "taskonaut.activity.identity", "taskonaut.activity.logical_identity", "taskonaut.usage.request_key",
    "taskonaut.model.alias", "taskonaut.model.name", "taskonaut.transport", "taskonaut.billing.basis",
    "taskonaut.artifact.id", "taskonaut.artifact.digest", "taskonaut.artifact.size",
    "taskonaut.browser.action", "taskonaut.browser.surface", "taskonaut.graph.node", "taskonaut.graph.visit",
    "taskonaut.error.type", "taskonaut.http.outcome", "http.request.method", HTTP_ROUTE_ATTRIBUTE, HTTP_STATUS_ATTRIBUTE,
    "taskonaut.sse.authority_cleanup",
    "temporalWorkflowID", "temporalRunID", "temporalActivityID", "temporalActivityAttempt",
    "taskonaut.temporal.namespace", "taskonaut.temporal.outcome",
})
# Only the authenticated history listing is phase-timed. The canonical OpenAPI
# operation id is stable route metadata; request paths and queries never enter
# a span.
HISTORY_LIST_OPERATION_ID = "listHistorySessions"
HistoryPhase = Literal["actor", "authority", "native", "legacy", "recheck"]
DatabaseArea = Literal["history", "connector"]
DB_ATTRIBUTES = frozenset(
    f"taskonaut.{area}.db.{metric}"
    for area in ("history", "connector")
    for metric in ("acquire_count", "acquire_us", "statement_count", "statement_us")
)
TIMING_ATTRIBUTES = DB_ATTRIBUTES | {
    "taskonaut.inference.slot_us", "taskonaut.inference.included_wait_us",
    "taskonaut.inference.gate_us", "taskonaut.inference.hold_us",
}
# Error status descriptions can carry free-form text; keep only a bounded category.
ERROR_REASON = "taskonaut.error.reason"
RPC_ERROR_REASONS = frozenset(
    f"rpc_{status.name.lower()}" for status in RPCStatusCode if status != RPCStatusCode.OK
)
ERROR_REASONS = RPC_ERROR_REASONS | frozenset({
    "rpc_unknown", "cancelled", "timeout", "client_disconnect", "application_error", "connector_error", "other",
})


@dataclass(slots=True)
class DatabaseTiming:
    area: DatabaseArea
    acquire_count: int = 0
    acquire_ns: int = 0
    statement_count: int = 0
    statement_ns: int = 0
    pending: dict[int, int] = field(default_factory=dict)

    def statement_started(self, execution: object) -> None:
        self.pending[id(execution)] = time.perf_counter_ns()

    def statement_finished(self, execution: object) -> None:
        started = self.pending.pop(id(execution), None)
        if started is not None:
            self.statement_count += 1
            self.statement_ns += time.perf_counter_ns() - started

    def attributes(self) -> dict[str, int]:
        if not (self.acquire_count or self.statement_count):
            return {}
        prefix = f"taskonaut.{self.area}.db."
        return {
            prefix + "acquire_count": self.acquire_count,
            prefix + "acquire_us": self.acquire_ns // 1000,
            prefix + "statement_count": self.statement_count,
            prefix + "statement_us": self.statement_ns // 1000,
        }


database_timing: ContextVar[DatabaseTiming | None] = ContextVar(
    "database_timing", default=None,
)


def _attributes(values: Mapping[str, Any] | None) -> dict[str, str | int | bool]:
    return {
        key: value for key, value in (values or {}).items() if (
            key == ERROR_REASON and isinstance(value, str) and value in ERROR_REASONS
            or key != ERROR_REASON and (
                key in TIMING_ATTRIBUTES and type(value) is int and value >= 0
                or key in ATTRIBUTES and (
                    type(value) in (int, bool) or isinstance(value, str) and 0 < len(value) <= 2000
                    and value.isascii() and value.isprintable()
                )
            )
        )
    }


def _error_reason(error: BaseException) -> str:
    if isinstance(error, RPCError):
        name = error.status.name if isinstance(error.status, RPCStatusCode) else ""
        reason = f"rpc_{name.lower()}" if name else ""
        return reason if reason in ERROR_REASONS else "rpc_unknown"
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ClientDisconnect):
        return "client_disconnect"
    if isinstance(error, ApplicationError):
        return "application_error"
    if isinstance(error, ConnectorError):
        return "connector_error"
    return "other"


def _safe_call(handler, *args, **kwargs):
    try:
        return handler(*args, **kwargs)
    except Exception:  # noqa: BLE001 - instrumentation must never retry or mask business execution
        return None


class SafeSpan(trace.Span):
    def __init__(self, span: trace.Span):
        self.span = span
        self.ended = False

    def get_span_context(self):
        return _safe_call(self.span.get_span_context) or trace.INVALID_SPAN_CONTEXT

    def is_recording(self):
        return bool(_safe_call(self.span.is_recording))

    def set_attribute(self, key, value):
        self.set_attributes({key: value})

    def set_attributes(self, attributes):
        _safe_call(self.span.set_attributes, _attributes(attributes))

    def add_event(self, name, attributes=None, timestamp=None):
        # Neither exception events nor SDK events are a content-free contract.
        return None

    def record_exception(self, exception, attributes=None, timestamp=None, escaped=False):
        # Exception types, messages and stacks may contain prompts or credentials.
        return None

    def set_status(self, status, description=None):
        if self.ended:
            return
        code = status.status_code if isinstance(status, trace.Status) else status
        _safe_call(self.span.set_status, trace.Status(code))

    def update_name(self, name):
        # Names are fixed when the span is created; dynamic SDK names are dropped.
        return None

    def end(self, end_time=None):
        if not self.ended:
            self.ended = True
            _safe_call(self.span.end, end_time=end_time)

    def add_link(self, context, attributes=None):
        _safe_call(self.span.add_link, _span_context(context))


class SafeTracer(trace.Tracer):
    def __init__(self, tracer: trace.Tracer):
        self.tracer = tracer

    def start_span(self, name, context=None, kind=trace.SpanKind.INTERNAL, attributes=None,
                   links=None, start_time=None, record_exception=False, set_status_on_exception=False,
                   *, _type: str | None = None, **_kwargs: Never):
        prefix = name.partition(":")[0]
        safe_name = name if name in NAMES else "temporal." + (prefix if prefix in TEMPORAL_NAMES else "operation")
        parent = trace.get_current_span(context).get_span_context()
        # Local callers may also carry vendor state. Keep existing IDs/flags,
        # but neither baggage nor arbitrary link/parent tracestate reaches us.
        parent_context = trace.set_span_in_context(trace.NonRecordingSpan(_span_context(parent)), Context())
        span = _safe_call(
            self.tracer.start_span, safe_name, context=parent_context, kind=kind,
            attributes=_attributes(attributes),
            links=[trace.Link(_span_context(link.context)) for link in links or ()], start_time=start_time,
            record_exception=False, set_status_on_exception=False,
        )
        return SafeSpan(span or trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT))

    @contextmanager
    # A standard context manager suffices for our scoped consumers; no SDK
    # private decorator is needed to also support decorating async functions.
    def start_as_current_span(self, name, context=None, kind=trace.SpanKind.INTERNAL, attributes=None,  # pyright: ignore[reportIncompatibleMethodOverride]
                              links=None, start_time=None, record_exception=False,
                              set_status_on_exception=False, end_on_exit=True,
                              *, _type: str | None = None, **_kwargs: Never):
        span = self.start_span(name, context, kind, attributes, links, start_time)
        with trace.use_span(span, end_on_exit=end_on_exit, record_exception=False, set_status_on_exception=False):
            try:
                yield span
            except BaseException as error:
                expected_cancel = isinstance(error, asyncio.CancelledError) and name in {
                    HTTP_REQUEST_SPAN, "taskonaut.temporal.workflow_start",
                }
                expected_disconnect = name == HTTP_REQUEST_SPAN and isinstance(error, ClientDisconnect)
                if not (expected_cancel or expected_disconnect):
                    reason = _safe_call(_error_reason, error) or "other"
                    span.set_attributes({ERROR_REASON: reason})
                    if name == "taskonaut.connector.request" and isinstance(error, ConnectorError):
                        status = error.status_code
                        if type(status) is int and 100 <= status <= 599:
                            span.set_attribute(HTTP_STATUS_ATTRIBUTE, status)
                    span.set_status(trace.StatusCode.ERROR)
                raise


def tracer() -> SafeTracer:
    return SafeTracer(_safe_call(trace.get_tracer, "taskonaut.correlation") or trace.NoOpTracer())


def record_stream_authority_cleanup() -> None:
    _safe_call(trace.get_current_span().set_attribute, "taskonaut.sse.authority_cleanup", True)


def _span_context(value: trace.SpanContext) -> trace.SpanContext:
    return trace.SpanContext(value.trace_id, value.span_id, value.is_remote, value.trace_flags)


@contextmanager
def history_phase(
    scope: Mapping[str, Any] | None, phase: HistoryPhase, *, owned_tracer: SafeTracer | None = None,
) -> Generator[None]:
    """Time one phase of the history listing read on its own request trace.

    Database totals are exclusive to the innermost sampled phase. Acquisition
    includes pool wait, connection setup and ping. Statement time includes
    the driver round trip and does not expose SQL, parameters or results.
    """
    route = scope.get("route") if scope is not None else None
    if getattr(route, "operation_id", None) != HISTORY_LIST_OPERATION_ID and (
        scope is not None or (outer := database_timing.get()) is None or outer.area != "history"
    ):
        yield
        return
    with database_phase("history", phase, owned_tracer=owned_tracer):
        yield


@contextmanager
def database_phase(
    area: DatabaseArea, phase: HistoryPhase | Literal["authorize"], *, owned_tracer: SafeTracer | None = None,
) -> Generator[None]:
    with (owned_tracer if owned_tracer is not None else tracer()).start_as_current_span(
        f"taskonaut.{area}.{phase}",
    ) as span:
        if not span.is_recording():
            yield
            return
        timing = DatabaseTiming(area)
        try:
            with database_timing.set(timing):
                yield
        finally:
            span.set_attributes(timing.attributes())


class TraceContext(TraceContextTextMapPropagator):
    """Validated traceparent only: no baggage or arbitrary vendor tracestate."""

    def extract(self, carrier, context=None, getter=None):
        from opentelemetry.propagators.textmap import default_getter
        if not isinstance(carrier, Mapping):
            return context if context is not None else Context()
        values = (getter or default_getter).get(carrier, "traceparent")
        value = values[0] if values and len(values) == 1 else ""
        # The W3C parser validates version, hex IDs, zero IDs and flags.
        if not isinstance(value, str) or len(value) != 55:
            value = ""
        return super().extract({"traceparent": value}, context=context if context is not None else Context())

    def inject(self, carrier, context=None, setter=None):
        from opentelemetry.propagators.textmap import default_setter
        values: dict[str, str] = {}
        super().inject(values, context=context)
        if "traceparent" in values:
            (setter or default_setter).set(carrier, "traceparent", values["traceparent"])


PROPAGATOR = TraceContext()


class CorrelationPayloadConverter(DefaultPayloadConverter):
    def from_payloads(self, payloads, type_hints=None):
        # This converter is scoped to optional tracing headers, never business
        # arguments. Corrupt correlation must not prevent authorized execution.
        return _safe_call(super().from_payloads, payloads, type_hints) or [{}]


class SafeWorkflowTracing(TracingWorkflowInboundInterceptor):
    def __init__(self, next):
        super().__init__(next)
        self.text_map_propagator = PROPAGATOR
        self.payload_converter = CorrelationPayloadConverter()


class CorrelationTracing(TracingInterceptor):
    def __init__(self, owned_tracer: SafeTracer | None = None):
        super().__init__(tracer=owned_tracer if owned_tracer is not None else tracer())
        self.text_map_propagator = PROPAGATOR
        self.payload_converter = CorrelationPayloadConverter()

    def workflow_interceptor_class(self, input):
        super().workflow_interceptor_class(input)
        return SafeWorkflowTracing


def scope_attributes(scope, *, call_id=None) -> dict[str, Any]:
    return _attributes({
        "taskonaut.session.id": scope.session_id, "taskonaut.turn.id": scope.turn_id,
        "taskonaut.root_run.id": scope.root_run_id, "taskonaut.call.id": call_id,
    })


def artifact_committed(scope, artifact, *, call_id=None, owned_tracer: SafeTracer | None = None) -> None:
    attributes = scope_attributes(scope, call_id=call_id)
    attributes.update({"taskonaut.artifact.id": artifact.id, "taskonaut.artifact.digest": artifact.digest,
                       "taskonaut.artifact.size": artifact.size})
    with (owned_tracer if owned_tracer is not None else tracer()).start_as_current_span("taskonaut.artifact.committed", attributes=attributes):
        pass


def activity_attributes(scope, info, *, call_id=None) -> dict[str, Any]:
    attributes = scope_attributes(scope, call_id=call_id)
    attributes.update({
        "taskonaut.activity.identity": f"{info.workflow_namespace}/{info.workflow_id}/{info.workflow_run_id}/{info.activity_id}/{info.attempt}",
        "taskonaut.activity.logical_identity": f"{info.workflow_namespace}/{info.workflow_id}/{scope.root_run_id}/{info.activity_id}",
        "taskonaut.temporal.namespace": info.workflow_namespace,
        "temporalWorkflowID": info.workflow_id, "temporalRunID": info.workflow_run_id,
        "temporalActivityID": info.activity_id, "temporalActivityAttempt": info.attempt,
    })
    return attributes


@contextmanager
def attached(value: context.Context) -> Generator[None]:
    token = context.attach(value)
    try:
        yield
    finally:
        context.detach(token)


@contextmanager
def tool_attempt(scope, call_id, *, tool=None, owned_tracer: SafeTracer | None = None) -> Generator[None]:
    started = time.monotonic()
    status = "ok"
    attributes = scope_attributes(scope, call_id=call_id)
    try:
        if workflow.in_workflow():
            # Temporal owns replay suppression and context propagation. Never keep
            # ordinary OTel spans alive across workflow yields.
            _safe_call(completed_span, "taskonaut.tool.call", attributes=attributes)
            yield
        else:
            with (owned_tracer if owned_tracer is not None else tracer()).start_as_current_span("taskonaut.tool.attempt", attributes=attributes):
                yield
    except BaseException:
        status = "error"
        raise
    finally:
        if not workflow.in_workflow():
            # Replay of workflow code would duplicate the event; the deployed
            # tool calls run in activities, where this branch is taken.
            log_event(
                "tool.call", f"tool {tool or 'unknown'}", tool=tool or "unknown", status=status,
                duration_ms=round((time.monotonic() - started) * 1000, 2), call_id=call_id,
            )


def runtime_role(runtime: Any) -> str:
    """The configured product role, or ``standalone`` for an unconfigured runtime."""
    role = getattr(getattr(runtime, "product_config", None), "role", None)
    return role if isinstance(role, str) and role else "standalone"


def traceparent(*, span: trace.Span | None = None) -> str:
    """Return the W3C header for the span, or an empty string when it is invalid."""
    value = _safe_call((span or trace.get_current_span()).get_span_context)
    if value is None or not value.is_valid:
        return ""
    flags = "01" if value.trace_flags.sampled else "00"
    return f"00-{value.trace_id:032x}-{value.span_id:016x}-{flags}"


class RequestTracing:
    """One content-free HTTP server span and one structured access event.

    Only a single validated inbound `traceparent` is accepted. Paths, queries,
    headers, bodies and client addresses are never recorded. This middleware is
    the only writer of the `http.request` event, so a request yields exactly one
    access record; a failed request adds one `exception` record next to it.
    """

    def __init__(
        self, app, owned_tracer: SafeTracer, *, role: str = "", report_internal_error: Callable[[], None] | None = None,
    ):
        self.app = app
        self.tracer = owned_tracer
        self.role = role
        self.report_internal_error = report_internal_error

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        with request_id.set(uuid4().hex):
            await self._request(scope, receive, send)

    async def _request(self, scope, receive, send):
        carrier: dict[str, list[str]] = {}
        for name, value in scope.get("headers") or ():
            if name == b"traceparent":
                carrier["traceparent"] = [value.decode("latin-1")]
                break
        parent = _safe_call(PROPAGATOR.extract, carrier) or Context()
        method = scope.get("method", "")
        health = scope.get("path") == "/health"
        started = time.monotonic()
        status = 500
        response_started = False
        with self.tracer.start_as_current_span(
            HTTP_REQUEST_SPAN, context=parent, kind=trace.SpanKind.SERVER,
            attributes={"http.request.method": method},
        ) as span:
            async def traced_send(message):
                nonlocal status, response_started
                if message["type"] == "http.response.start":
                    response_started = True
                    status = int(message["status"])
                    span.set_attributes({
                        HTTP_ROUTE_ATTRIBUTE: _route(scope), HTTP_STATUS_ATTRIBUTE: status,
                    })
                    header = traceparent(span=span)
                    if header:
                        # The client reports this identifier with a failed action.
                        message["headers"] = [
                            *(message.get("headers") or ()), (b"traceparent", header.encode("ascii")),
                        ]
                await send(message)

            try:
                await self.app(scope, receive, traced_send)
            except BaseException as error:
                if isinstance(error, (ClientDisconnect, asyncio.CancelledError)):
                    outcome = "disconnected" if isinstance(error, ClientDisconnect) else "cancelled"
                    span.set_attributes({HTTP_ROUTE_ATTRIBUTE: _route(scope), "taskonaut.http.outcome": outcome})
                    if response_started and status >= 500:
                        span.set_status(trace.StatusCode.ERROR)
                    self._access(method, _route(scope), status if response_started else None, started,
                                 level="info", outcome=outcome)
                    raise
                # The message may carry prompts or credentials; the type is not.
                span.set_attribute("taskonaut.error.type", type(error).__name__)
                route = _route(scope)
                if not health:
                    log_event(
                        "exception", f"{method} {route} failed", level="error", handled=False,
                        deduplicate=False, route=route, method=method, exception_type=type(error).__name__,
                        fingerprint=fingerprint(error),
                    )
                self._access(method, route, status if response_started else None, started,
                             level="error", outcome="error")
                if (
                    self.report_internal_error is not None
                    and not health
                    and not response_started
                    and isinstance(error, Exception)
                    and not isinstance(error, ClientDisconnect)
                ):
                    _safe_call(self.report_internal_error)
                raise
            if self.report_internal_error is not None and not health and response_started and status == 500:
                _safe_call(self.report_internal_error)
            if status >= 500:
                span.set_status(trace.StatusCode.ERROR)
            if status >= 500 and not health:
                message = f"HTTP {status}"
                log_event(
                    "exception", message, level="error", handled=True, deduplicate=False,
                    route=_route(scope), method=method, status=status,
                    exception_type="HTTPException", exception_message=message, stack=[],
                    fingerprint=hashlib.sha256(f"HTTPException\n{_route(scope)}\n{status}".encode()).hexdigest()[:16],
                )
            self._access(method, _route(scope), status, started, level="warn" if status >= 500 else "info")

    def _access(self, method: str, route: str, status: int | None, started: float, *,
                level: str, outcome: str = "") -> None:
        fields: dict[str, str | int] = {}
        if status is not None:
            fields["status"] = status
        if outcome:
            fields["outcome"] = outcome
        log_event(
            "http.request", f"{method} {route} {status if status is not None else outcome}",
            level=level, deduplicate=False, method=method, route=route, **fields,
            duration_ms=round((time.monotonic() - started) * 1000, 2), role=self.role,
        )


def _route(scope) -> str:
    """The matched route template only; the request path and query stay out."""
    return getattr(scope.get("route"), "path", "") or ""
