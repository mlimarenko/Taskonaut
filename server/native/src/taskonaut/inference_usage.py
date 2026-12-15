"""Observe new gateway requests without changing the native SDK's execution.

Only explicitly reported LiteLLM USD amounts are actual cost. In particular,
streaming response headers precede generation and are never a final price.
The decimal/usage rules mirror app.spend, without importing its legacy state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import zlib
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import anyio
import httpx2 as httpx
from opentelemetry import trace
from pydantic_ai.messages import ModelResponse
from sqlalchemy import BigInteger, Integer, String, case, func
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .contracts import RunScope
from .models import Base, now
from .structured_logging import log_event
from .telemetry import scope_attributes
from .usage_projection import ProjectionError, UsageProjection

if TYPE_CHECKING:
    from .database import Database
    from .inference_routes import InferenceRoute
    from .product_inference import Admission
    from .settings import Settings

log = logging.getLogger(__name__)
MAX_CAPTURE_BYTES = 256 * 1024
WRITE_TIMEOUT_SECONDS = 1.0
MAX_REJECTION_BYTES = 16 * 1024
FALLBACK_REJECTIONS = {
    402: {"insufficient_balance", "payment_required"},
    429: {"rate_limit_error", "rate_limit_exceeded", "insufficient_quota"},
    503: {"overloaded_error", "model_unavailable", "no_available_deployments"},
}


def _confirmed_rejection(status: int, content: bytes | bytearray) -> bool:
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        return False
    if not isinstance(body, dict) or body.keys() != {"error"} or not isinstance(error := body["error"], dict):
        return False
    codes = FALLBACK_REJECTIONS.get(status, ())
    code, kind = error.get("code"), error.get("type")
    if not isinstance(kind, str):
        return False
    if status == 503 and kind == "service_unavailable_error":
        return code == "server_is_overloaded"
    # LiteLLM wraps a provider 402 as invalid_request_error. It can also
    # return 429 for a gateway budget denial, so a different type wins.
    if kind not in codes and not (status == 402 and kind == "invalid_request_error"):
        return False
    if type(code) is int:
        code = str(code)
    return (code is None and kind in codes) or isinstance(code, str) and (code == str(status) or code in codes)


class InferenceUsage(Base):
    """Content-free, per-HTTP-attempt ledger; no historical price backfill.

    IDs are not foreign keys: deleting a conversation must not erase spend.
    Consumers sum Decimal(cost_usd) and separately report missing/pending rows.
    A unique gateway receipt prevents counting one reported charge twice.
    """

    __tablename__ = "taskonaut_inference_usage"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    turn_id: Mapped[str] = mapped_column(String(36), index=True)
    actor_id: Mapped[str] = mapped_column(String(512), index=True)
    model: Mapped[str] = mapped_column(String(200))
    response_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider: Mapped[str] = mapped_column(String(30), default="litellm")
    provider_request_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    response_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider_scope: Mapped[str] = mapped_column(String(64))
    # Which provider operation this physical request performed. Historical rows
    # written before v31 did not record it, so the projection reports them as
    # unrecorded instead of assuming a generation call.
    operation: Mapped[str | None] = mapped_column(String(30), nullable=True)
    receipt_key: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), index=True)
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    provider_timestamp: Mapped[str | None] = mapped_column(String(40), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_usd: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cost_status: Mapped[str] = mapped_column(String(20), default="missing")
    cost_source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    coverage_error: Mapped[str | None] = mapped_column(String(50), nullable=True)
    graph_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    authority_root_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    authority_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    graph_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    graph_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    graph_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    graph_visit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    graph_policy_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    graph_effort: Mapped[str | None] = mapped_column(String(20), nullable=True)


def money(value: object) -> str | None:
    """Legacy finite/nonnegative USD validation, with bounded canonical output."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        if len(str(value)) > 100:
            return None
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        if number == 0:
            return "0"
        exponent = number.as_tuple().exponent
        if number.adjusted() > 30 or not isinstance(exponent, int) or exponent < -60:
            return None
        result = format(number, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result
    except (InvalidOperation, ValueError):
        return None


def _identity(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable():
        return value
    return None


def _tokens(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _timestamp(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class FallbackAttempt:
    model: str
    rejected_request_key: str


@dataclass
class InferenceActivity:
    database: Database
    scope: RunScope
    identity: str
    requests: int = 0
    latest: UsageCapture | None = None
    logical_identity: str | None = None
    admission_error: Exception | None = None
    foreground: bool = False
    broker_received_at: str | None = None
    acceptance_policy_digest: str | None = None
    acceptance_policy_verified: bool = False
    budget_digest: str | None = None
    budget_verified: bool = False
    fallback: FallbackAttempt | None = None

    def capture(self, request: httpx.Request) -> UsageCapture:
        self.requests += 1
        suffix = "/fallback" if self.fallback is not None else ""
        key = hashlib.sha256(f"{self.identity}/{self.requests}{suffix}".encode()).hexdigest()
        self.latest = UsageCapture(self, key, request)
        return self.latest

    async def result(self, response: object) -> None:
        # SDK usage is a fallback for oversized/encoded wire payloads. Never
        # attribute an aggregate result to several physical request attempts.
        if self.requests == 1 and self.latest and isinstance(response, ModelResponse):
            self.latest.native_usage(response)
            await self.latest.persist()


INFERENCE_ACTIVITY: ContextVar[InferenceActivity | None] = ContextVar("taskonaut_inference_activity", default=None)


def usage_upsert(values: dict[str, Any], *, postgres: bool):
    """One canonical usage row per request key; a retry updates, never duplicates."""
    insert = postgres_insert if postgres else sqlite_insert
    statement = insert(InferenceUsage).values(**values)
    stable = {"id", "request_key", "session_id", "turn_id", "actor_id", "model", "provider", "created_at", "operation"}
    updates = {key: getattr(statement.excluded, key) for key in values if key not in stable}
    for key in ("cost_usd", "cost_source", "receipt_key"):
        if key in updates:
            updates[key] = func.coalesce(getattr(InferenceUsage, key), updates[key])
    if "cost_status" in updates:
        updates["cost_status"] = case(
            (InferenceUsage.cost_usd.is_not(None), "actual"), else_=statement.excluded.cost_status,
        )
    return statement.on_conflict_do_update(index_elements=["request_key"], set_=updates)


class UsageCapture:
    """Bounded, transient parsing; only allowlisted billing fields reach SQL."""

    def __init__(self, activity: InferenceActivity, key: str, request: httpx.Request):
        self.activity = activity
        policy = activity.database.settings.inference_acceptance
        self.acceptance_policy_digest = (
            activity.acceptance_policy_digest if activity.acceptance_policy_verified else
            request.extensions.get("taskonaut_acceptance_policy_digest", policy.policy_digest if policy is not None else None)
        )
        budget = activity.database.settings.inference_budget
        self.budget_digest = (
            activity.budget_digest if activity.budget_verified else
            request.extensions.get("taskonaut_budget_digest", budget.digest if budget is not None else None)
        )
        scope = activity.scope
        # Hash only the gateway endpoint, never a key, user-info, or query string.
        base = request.url.path.rstrip("/")
        operation = "inference"
        for suffix in ("/responses/compact", "/responses", "/chat/completions", "/decisions"):
            if base.endswith(suffix):
                # Provider-side conversation compaction is real inference, not a
                # free mechanical preparation step; record it by name.
                operation = "context_preparation" if suffix == "/responses/compact" else "inference"
                base = base.removesuffix(suffix).removesuffix("/v1")
                break
        endpoint = f"{request.url.scheme}://{request.url.host}:{request.url.port}{base}"
        self.values: dict[str, Any] = {
            "id": key, "request_key": key, "session_id": scope.session_id,
            "turn_id": scope.turn_id, "actor_id": scope.actor_id, "model": scope.model,
            "provider": "litellm", "provider_scope": hashlib.sha256(endpoint.encode()).hexdigest(),
            "operation": operation,
            "created_at": now(), "cost_status": "missing", "status": "pending",
        }
        if pin := scope.graph:
            self.values.update(
                graph_run_id=pin.run_id, graph_revision=pin.graph.revision, graph_digest=pin.manifest_digest,
                graph_node_id=pin.node_id, graph_visit=pin.visit, graph_policy_digest=pin.policy_digest,
                graph_effort=pin.selection.effort.value if pin.selection and pin.selection.effort else None,
            )
            if scope.authority_id is not None:
                self.values.update(authority_root_id=pin.run_id, authority_id=scope.authority_id)
        # The SDK's JSON request is already materialized. Read only the route
        # alias; never retain or write input, metadata, headers, or credentials.
        self.request_streaming: bool | None = None
        try:
            body = json.loads(request.content)
            if isinstance(body, dict):
                self.request_streaming = body.get("stream", False) is True
                if model := _identity(body.get("model")):
                    self.values["model"] = model
        except (ValueError, httpx.RequestNotRead, RecursionError):
            pass
        if route := request.extensions.get("taskonaut_route"):
            self.values["provider"] = route.transport
            self.values["model"] = route.alias
        self.streaming = False
        self.buffer = b""
        self.event = b""
        self.projection = UsageProjection(max_bytes=MAX_CAPTURE_BYTES)
        self.projection_failed = False
        self._projection_reason = "invalid_usage_body"
        self.data_line: bool | None = None
        self.data_space = False
        self.event_has_data = False
        self.event_has_payload = False
        self.disabled = False
        self.finished = False
        self._finish_task: asyncio.Task[None] | None = None
        self.exhausted = False
        self.terminal = False
        self.decoder = None
        self.admission: Admission | None = None
        self.gateway_call_id: str | None = None
        self.span: trace.Span = trace.INVALID_SPAN
        self.upstream_status: int | None = None
        self.graph_output: tuple[str, str, int] | None = None
        self.started = time.monotonic()

    def start_attempt(self, route: InferenceRoute | None) -> None:
        self.started = time.monotonic()
        attributes = scope_attributes(self.activity.scope)
        attributes.update({
            "taskonaut.activity.identity": self.activity.identity,
            "taskonaut.activity.logical_identity": self.activity.logical_identity,
            "taskonaut.usage.request_key": self.values["request_key"],
        })
        if route is not None:
            attributes.update({
                "taskonaut.model.alias": route.alias, "taskonaut.model.name": route.model,
                "taskonaut.transport": route.transport,
                "taskonaut.billing.basis": "provider_reported",
            })
        self.span = self.activity.database.tracer.start_span("taskonaut.inference.attempt", attributes=attributes)

    def end_attempt(self) -> None:
        if self.values["status"] in {"failed", "interrupted", "not_dispatched"}:
            self.span.set_status(trace.StatusCode.ERROR)
        self.span.end()

    def headers(self, response: httpx.Response) -> None:
        self.upstream_status = response.status_code
        self.span.set_attribute("http.response.status_code", self.upstream_status)
        self.streaming = (
            (self.request_streaming is True and response.is_success)
            or "text/event-stream" in response.headers.get("content-type", "").lower()
        )
        self.values["status"] = "pending" if response.is_success else "failed"
        gateway = self.values["provider"] == "litellm"
        self.gateway_call_id = _identity(response.headers.get("x-litellm-call-id")) if gateway else None
        identifier = self.gateway_call_id or _identity(response.headers.get("x-request-id"))
        self.values["provider_request_id"] = identifier
        if identifier:
            self.values["receipt_key"] = hashlib.sha256(
                f"{self.values['provider_scope']}/{identifier}".encode()
            ).hexdigest()
        if (
            gateway and self.request_streaming is False and not self.streaming
            and (cost := money(response.headers.get("x-litellm-response-cost"))) is not None
        ):
            self.values.update(cost_usd=cost, cost_status="actual", cost_source="response_header")
        encoding = response.headers.get("content-encoding", "identity").lower()
        if encoding in {"gzip", "deflate"}:
            self.decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        elif encoding != "identity":
            self.disabled = True
            self.values["coverage_error"] = "unsupported_content_encoding"

    def consume(self, value: object, *, final: bool) -> None:
        if not isinstance(value, dict):
            return
        payload = value.get("response", value)
        if not isinstance(payload, dict):
            return
        for source, target in (("id", "response_id"), ("model", "response_model")):
            if identifier := _identity(payload.get(source)):
                self.values[target] = identifier
        if timestamp := _timestamp(payload.get("created_at", payload.get("created"))):
            self.values["provider_timestamp"] = timestamp
        if not final:
            return
        usage = payload.get("usage")
        if isinstance(usage, dict):
            details = usage.get("input_tokens_details", usage.get("prompt_tokens_details"))
            details = details if isinstance(details, dict) else {}
            output = usage.get("output_tokens_details", usage.get("completion_tokens_details"))
            output = output if isinstance(output, dict) else {}
            fields = {
                "input_tokens": usage.get("input_tokens", usage.get("prompt_tokens")),
                "output_tokens": usage.get("output_tokens", usage.get("completion_tokens")),
                "total_tokens": usage.get("total_tokens"),
                "cache_read_tokens": usage.get("cache_read_input_tokens", details.get("cached_tokens")),
                "cache_write_tokens": usage.get("cache_creation_input_tokens", details.get(
                    "cache_write_tokens", details.get("cache_creation_tokens")
                )),
                "reasoning_tokens": usage.get("reasoning_tokens", output.get("reasoning_tokens")),
            }
            self.values.update({key: count for key, raw in fields.items() if (count := _tokens(raw)) is not None})
        # Match the legacy optional LiteLLM extension, including Responses'
        # nested terminal response. Never use SDK price estimates.
        if self.values["provider"] != "litellm":
            return
        for source, field in (
            (value, "x_litellm_response_cost"), (payload, "x_litellm_response_cost"),
            (usage, "x_litellm_response_cost"), (usage, "cost"),
        ):
            if isinstance(source, dict) and (cost := money(source.get(field))) is not None:
                self.values.update(cost_usd=cost, cost_status="actual", cost_source="response_usage")

    def _event(self) -> None:
        if self.event.rstrip(b"\r") == b"[DONE]":
            self.terminal = True
        elif self.event_has_payload and not self.projection_failed:
            try:
                value = self.projection.finish()
                kind = value.get("type")
                final = kind in {"response.completed", "response.failed", "response.incomplete"}
                # Chat Completions' final usage-only chunk is also a receipt.
                final = final or (
                    kind is None and value.get("choices") == [] and isinstance(value.get("usage"), dict)
                )
                self.consume(value, final=final)
                if kind in {"response.completed", "response.failed", "response.incomplete"}:
                    self.terminal = True
                    self.values["status"] = {
                        "response.completed": "completed", "response.failed": "failed",
                        "response.incomplete": "interrupted",
                    }[kind]
            except (ValueError, RecursionError, InvalidOperation, OverflowError) as error:
                self._projection_error(error)
                self.values["coverage_error"] = self._projection_reason
        elif self.event_has_payload:
            # [DONE] is not JSON. Only report a parse failure after its complete
            # event has been distinguished from the protocol sentinel.
            self.values["coverage_error"] = self._projection_reason
        self.event = b""
        self.event_has_data = False
        self.event_has_payload = False
        self.projection = UsageProjection(max_bytes=MAX_CAPTURE_BYTES)
        self.projection_failed = False

    def _projection_error(self, error: Exception) -> None:
        self.projection_failed = True
        self._projection_reason = (
            str(error) if isinstance(error, ProjectionError) and str(error) != "invalid_usage_json"
            else "invalid_usage_frame" if self.streaming else "invalid_usage_body"
        )

    def _project(self, data: bytes) -> None:
        if self.streaming:
            self.event = (self.event + data)[:16]
            self.event_has_payload = self.event_has_payload or bool(data.strip())
        if not self.projection_failed:
            try:
                self.projection.feed(data)
            except (ValueError, RecursionError, InvalidOperation, OverflowError) as error:
                self._projection_error(error)

    def _line_part(self, data: bytes) -> None:
        if self.data_line is None:
            size = min(5 - len(self.buffer), len(data))
            self.buffer += data[:size]
            data = data[size:]
            if len(self.buffer) < 5:
                return
            self.data_line = self.buffer == b"data:"
            self.buffer = b""
            if self.data_line:
                if self.event_has_data:
                    self._project(b"\n")
                self.event_has_data, self.data_space = True, True
        if self.data_line and data:
            if self.data_space:
                data = data.removeprefix(b" ")
                self.data_space = False
            self._project(data)

    def _end_line(self) -> None:
        if self.data_line is None and self.buffer in {b"", b"\r"}:
            self._event()
        self.buffer, self.data_line = b"", None
        self.data_space = False

    def _piece(self, piece: bytes) -> None:
        if not self.streaming:
            self._project(piece)
            return
        parts = piece.split(b"\n")
        for index, part in enumerate(parts):
            # A CR belongs to the SSE line ending, including when its LF
            # arrives in the following transport chunk.
            self._line_part(part)
            if index < len(parts) - 1:
                self._end_line()

    def feed(self, chunk: bytes) -> None:
        if self.disabled:
            return
        try:
            # Both wire chunks and compressed output are processed in bounded
            # pieces. Model content is validated and skipped by the projector.
            for offset in range(0, max(1, len(chunk)), 16 * 1024):
                piece = chunk[offset:offset + 16 * 1024]
                if self.decoder is None:
                    self._piece(piece)
                    continue
                while True:
                    decoded = self.decoder.decompress(piece, 16 * 1024)
                    self._piece(decoded)
                    if self.decoder.eof:
                        break
                    piece = self.decoder.unconsumed_tail
                    # Input can be exhausted while zlib still holds decoded
                    # bytes. Drain with empty input, keeping every output bounded.
                    if not piece and not decoded:
                        break
        except (ValueError, OverflowError, zlib.error):
            self.disabled = True
            self.buffer = self.event = b""
            self.values["coverage_error"] = "invalid_usage_encoding"

    def native_usage(self, response: ModelResponse) -> None:
        if response_id := _identity(response.provider_response_id):
            self.values.setdefault("response_id", response_id)
        usage = response.usage
        fields = {
            "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_tokens, "cache_write_tokens": usage.cache_write_tokens,
            "reasoning_tokens": usage.details.get("reasoning_tokens"),
        }
        # SDK defaults are zero for each omitted field. Only the wire parser
        # can prove an actual zero; keep unknown per-field coverage nullable.
        for key, raw in fields.items():
            if (count := _tokens(raw)) is not None and count > 0:
                self.values.setdefault(key, count)
        if (
            "total_tokens" not in self.values
            and all(key in self.values for key in ("input_tokens", "output_tokens"))
            and (total := _tokens(self.values["input_tokens"] + self.values["output_tokens"])) is not None
        ):
            self.values["total_tokens"] = total

    async def finish(self, *, exhausted: bool) -> None:
        if self.finished:
            if self._finish_task is not None:
                from .product_inference import drain
                await drain(self._finish_task)
            return
        self.finished = True
        self.exhausted = exhausted
        self.feed(b"")
        if not self.disabled:
            if self.streaming:
                self._end_line()
                self._event()
            elif exhausted:
                try:
                    if self.projection_failed:
                        self.values["coverage_error"] = self._projection_reason
                    else:
                        self.consume(self.projection.finish(), final=True)
                except (ValueError, RecursionError, InvalidOperation, OverflowError) as error:
                    self._projection_error(error)
                    self.values["coverage_error"] = self._projection_reason
        self.buffer = self.event = b""
        self.decoder = None
        if self.values["status"] == "pending":
            self.values["status"] = "completed" if (self.terminal or (exhausted and not self.streaming)) else "interrupted"
        self.values["finished_at"] = now()
        self._log_attempt()
        async def settle() -> None:
            with anyio.CancelScope(shield=True):
                await self.persist()
        self._finish_task = asyncio.create_task(settle())
        from .product_inference import drain
        await drain(self._finish_task)

    def _log_attempt(self) -> None:
        outcome = self.values["status"]
        cost = self.values.get("cost_usd")
        try:
            # Only an explicitly reported amount is actual cost; telemetry
            # aggregation needs a number, so the Decimal is narrowed here and
            # never re-priced or defaulted to zero.
            cost_usd = float(cost) if cost is not None else None
        except (TypeError, ValueError):
            cost_usd = None
        span = self.span if self.span.get_span_context().is_valid else trace.get_current_span()
        with trace.use_span(span, record_exception=False, set_status_on_exception=False):
            log_event(
                "inference.attempt", "inference attempt", deduplicate=False,
                model_alias=self.values.get("model"), transport=self.values.get("provider"),
                status="ok" if outcome == "completed" else "error", outcome=outcome,
                upstream_status=self.upstream_status,
                duration_ms=round((time.monotonic() - self.started) * 1000, 2),
                cost_usd=cost_usd, input_tokens=self.values.get("input_tokens"),
                output_tokens=self.values.get("output_tokens"), request_key=self.values.get("request_key"),
            )

    async def persist(self) -> None:
        """Analytics failure cannot fail/retry a successful provider request.

        The pre-dispatch row retains missing coverage if final persistence fails.
        If both writes fail, emit a safe operational warning; there is no claim
        of durable accounting while the database itself is unavailable.
        """
        try:
            if self.admission is not None:
                async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                    await self.admission.service.observe(self)
            else:
                await self._write()
        except IntegrityError:
            # A different HTTP attempt reported a receipt already consumed by
            # another row. Retain this attempt as missing; never double bill it.
            self.values.update(
                receipt_key=None, cost_usd=None, cost_status="missing", cost_source=None,
                coverage_error="duplicate_provider_receipt",
            )
            try:
                if self.admission is not None:
                    async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                        await self.admission.service.observe(self)
                else:
                    await self._write()
            except Exception:  # noqa: BLE001 - analytics must not trigger a paid inference retry
                self._write_failed()
        except Exception:  # noqa: BLE001 - analytics must not trigger a paid inference retry
            self._write_failed()

    def _write_failed(self) -> None:
        log.warning(
            "Native inference usage write failed; accounting coverage is incomplete (request %s).",
            self.values["request_key"],
        )

    async def _write(self) -> None:
        database = self.activity.database
        values = {
            **self.values,
            # An unpriced observation must not reserve the sole priced receipt
            # if another attempt subsequently observes its final amount.
            "receipt_key": self.values.get("receipt_key") if self.values.get("cost_usd") is not None else None,
        }
        statement = usage_upsert(values, postgres=bool(database.settings.postgres_url))
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
            async with database.sessions.begin() as db:
                await db.execute(statement)


async def settle_graph_output(capture: UsageCapture, *, actual_bytes: int, digest: str) -> None:
    """Settle a reserved graph output hold with the bytes actually consumed.

    A completed response settles its whole stream; a failed or interrupted one
    releases the hold with whatever the consumer already read, which is zero
    when the body was never read.
    """
    if capture.graph_output is None:
        return
    identity, fingerprint, _ = capture.graph_output
    database, scope = capture.activity.database, capture.activity.scope
    async with database.sessions.begin() as db:
        await database.graphs.settle_output(
            db, scope, identity, fingerprint=fingerprint, actual_bytes=actual_bytes,
            result_digest=digest,
        )
    await database.authorize_scope(scope)


class ObservedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, capture: UsageCapture):
        self.stream, self.capture = stream, capture
        self.output_size = 0
        self.output_digest = hashlib.sha256()
        self._upstream_wait_ns = 0
        self._chunk_processing_ns = 0
        self._feed_ns = 0
        self._downstream_pause_ns = 0
        self._yield_started_ns: int | None = None
        self._chunks_received = 0
        self._boundary_observed = False
        self._reading: asyncio.Task[bytes] | None = None

    def _end_downstream_pause(self) -> None:
        if self._yield_started_ns is not None:
            self._downstream_pause_ns += time.monotonic_ns() - self._yield_started_ns
            self._yield_started_ns = None

    def _observe_boundary(self, boundary: str) -> None:
        admission = self.capture.admission
        if admission is None or self._boundary_observed:
            return
        self._boundary_observed = True
        self._end_downstream_pause()
        log_event(
            "inference.stream_boundary", "inference stream boundary",
            turn_id=self.capture.activity.scope.turn_id, broker_request_id=admission.id,
            boundary=boundary, boundary_at=now(), chunks_received=self._chunks_received,
            upstream_wait_ns=self._upstream_wait_ns, chunk_processing_ns=self._chunk_processing_ns,
            downstream_pause_ns=self._downstream_pause_ns,
        )

    async def _read(self, iterator: AsyncIterator[bytes]) -> bytes:
        chunk = await anext(iterator)
        self._chunks_received += 1
        if self.capture.graph_output is not None:
            _, _, hold = self.capture.graph_output
            if self.output_size + len(chunk) > hold:
                from .agent_graph_service import GraphBudgetExceeded

                raise GraphBudgetExceeded("The model response exceeds its reserved output allowance.")
            self.output_size += len(chunk)
            self.output_digest.update(chunk)
        # A usage receipt is earned at ingress, even if the next read fails or delivery is revoked.
        started = time.monotonic_ns()
        try:
            self.capture.feed(chunk)
        finally:
            self._feed_ns += time.monotonic_ns() - started
        return chunk

    async def _stop_reading(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
            await asyncio.gather(self._reading, return_exceptions=True)
            self._reading = None

    async def _batch(self, iterator: AsyncIterator[bytes]) -> bytes:
        if self._reading is None:
            first = await self._read(iterator)
        else:
            first = await self._reading
            self._reading = None
        if self.capture.graph_output is None or not self.capture.streaming or self._chunks_received == 1:
            return first

        # One outstanding read survives a timed flush; never cancel the provider to release a batch.
        batch = bytearray(first)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 0.05
        while len(batch) < 16 * 1024 and (remaining := deadline - loop.time()) > 0:
            self._reading = asyncio.create_task(self._read(iterator))
            done, _ = await asyncio.wait((self._reading,), timeout=remaining)
            if not done or self._reading.exception() is not None:
                break
            batch.extend(self._reading.result())
            self._reading = None
        return bytes(batch)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        exhausted = False
        try:
            iterator = self.stream.__aiter__()
            while True:
                # Reattach only while executing provider/ledger work, never
                # across a yield into an unrelated caller's context.
                with trace.use_span(self.capture.span, record_exception=False, set_status_on_exception=False):
                    requested_at = time.monotonic_ns()
                    feed_before = self._feed_ns
                    try:
                        try:
                            chunk = await self._batch(iterator)
                        finally:
                            received_at = time.monotonic_ns()
                            # A read that finishes outside this interval is already timed
                            # by authorization or the downstream pause.
                            feed = self._feed_ns - feed_before
                            self._chunk_processing_ns += feed
                            self._upstream_wait_ns += received_at - requested_at - feed
                    except StopAsyncIteration:
                        exhausted = True
                        break
                    try:
                        if self.capture.graph_output is not None:
                            await self.capture.activity.database.authorize_scope(self.capture.activity.scope)
                    finally:
                        self._chunk_processing_ns += time.monotonic_ns() - received_at
                self._yield_started_ns = time.monotonic_ns()
                try:
                    yield chunk
                finally:
                    self._end_downstream_pause()
        finally:
            try:
                with trace.use_span(self.capture.span, record_exception=False, set_status_on_exception=False):
                    await self._stop_reading()
                    self._observe_boundary("eof" if exhausted else "interrupted")
                    await self.capture.finish(exhausted=exhausted)
                    # A failed or interrupted stream still consumed provider bytes;
                    # release its hold with exactly those bytes.
                    await self._settle_graph_output()
            finally:
                self.capture.end_attempt()

    async def _settle_graph_output(self) -> None:
        await settle_graph_output(
            self.capture, actual_bytes=self.output_size, digest=self.output_digest.hexdigest(),
        )

    async def aclose(self) -> None:
        try:
            with trace.use_span(self.capture.span, record_exception=False, set_status_on_exception=False):
                self._observe_boundary("closed")
                await self._stop_reading()
                await self.stream.aclose()
        finally:
            try:
                await self.capture.finish(exhausted=False)
                await self._settle_graph_output()
            finally:
                try:
                    if self.capture.admission is not None:
                        from .product_inference import drain
                        await drain(asyncio.create_task(self.capture.admission.close()))
                finally:
                    self.capture.end_attempt()


class InferenceUsageTransport(httpx.AsyncBaseTransport):
    """Admit and observe each physical request, including an explicit fallback."""

    def __init__(
        self, transport: httpx.AsyncBaseTransport | None = None, *, require_admission: bool = False,
        route: InferenceRoute | None = None, settings: Settings | None = None,
    ):
        self.transport = transport if transport is not None else httpx.AsyncHTTPTransport()
        self.require_admission = require_admission
        self.route, self.settings = route, settings

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        received_at = now()
        context = INFERENCE_ACTIVITY.get()
        settings = self.settings or (context.database.settings if context is not None else None)
        fallback = context.fallback if context is not None else None
        route = request.extensions.get("taskonaut_route")
        if fallback is None:
            route = self.route or route
        elif route is None or route.alias != fallback.model:
            raise PermissionError("The fallback request is missing its admitted model route.")
        if route is not None:
            if route.transport != "litellm":
                raise PermissionError("Native subscription routes cannot be used as gateway routes.")
            if settings is None or settings.route_for(route.alias).authority_identity != route.authority_identity or (
                context is not None and (fallback.model if fallback else context.scope.model) != route.alias
            ):
                raise PermissionError("The model/account route changed before dispatch.")
            request.extensions["taskonaut_route"] = route
        if route is not None:
            body = json.loads(request.content)
            if not isinstance(body, dict) or body.get("model") != route.model:
                raise PermissionError("The model route changed.")
        generation = request.method == "POST" and request.url.path.rstrip("/").endswith(
            ("/responses", "/responses/compact", "/chat/completions", "/decisions")
        )
        required = self.require_admission or (route is not None and route.protocol == "decisions") or (
            context is not None and context.database.settings.product_mode == "existing"
        )
        if not generation:
            if required:
                from .product_inference import InferenceAdmissionError
                error = InferenceAdmissionError("This native model operation has no product admission route.")
                if context is not None:
                    context.admission_error = error
                raise error
            return await self.transport.handle_async_request(request)
        if context is None:
            if route is not None:
                raise PermissionError("Configured model routes require an authorized native activity.")
            if self.require_admission:
                from .product_inference import InferenceAdmissionError
                raise InferenceAdmissionError("Product model dispatch requires an authorized native activity.")
            return await self.transport.handle_async_request(request)
        capture = context.capture(request)
        standalone_replay_fence = False
        service = getattr(context.database, "product_inference", None)
        if service is None and required:
            from .product_inference import InferenceAdmissionError
            context.admission_error = InferenceAdmissionError("Product inference admission is not configured.")
            raise context.admission_error
        if service is not None:
            if service.remote:
                if fallback is not None:
                    raise PermissionError("Only the broker can dispatch the fallback.")
                # Only the broker writes the ledger for this physical request.
                # The SDK sees the unchanged response stream; no nested agent.
                try:
                    proxied = service.proxy_request(request, capture)
                except Exception as error:
                    context.admission_error = error
                    raise
                context.latest = None
                response = await self.transport.handle_async_request(proxied)
                if response.headers.get("x-taskonaut-inference-denied") == "1":
                    from .product_inference import InferenceAdmissionError, transported_denial_basis
                    basis = transported_denial_basis(response.headers.get("x-taskonaut-inference-basis"))
                    context.admission_error = InferenceAdmissionError(
                        "Product broker admission refused.", basis=basis,
                    )
                return response
            try:
                await service.admit(request, capture)
            except Exception as error:
                # OpenAI wraps transport exceptions. Preserve safe admission
                # classification for the Temporal inbound interceptor.
                context.admission_error = error
                raise
        else:
            if route is not None:
                from .models import User
                async with context.database.sessions() as db:
                    actor = await db.get(User, context.scope.actor_id)
                if actor is None or not actor.enabled:
                    raise PermissionError("Model actor is unavailable.")
                route.authorize(actor.role)
            if context.scope.graph is not None:
                # One transaction reserves a physical request against the same
                # admitted manifest before a standalone transport can send I/O.
                try:
                    async with context.database.sessions.begin() as db:
                        await context.database.authorize_scope(context.scope, db=db)
                        physical_key = capture.values["request_key"]
                        capture.graph_output = await context.database.graphs.admit_inference(
                            db, context.scope, json.loads(request.content), capture.values, product=False,
                            logical_identity=context.logical_identity,
                            fingerprint=hashlib.sha256(request.content).hexdigest(),
                            fallback=fallback, request_ordinal=context.requests,
                            responses=request.url.path.rstrip("/").endswith("/responses"),
                        )
                        standalone_replay_fence = capture.values["request_key"] != physical_key
                        await db.execute(usage_upsert(
                            capture.values, postgres=bool(context.database.settings.postgres_url),
                        ))
                except PermissionError as error:
                    from .agent_graph_service import GraphBudgetExceeded
                    if isinstance(error, GraphBudgetExceeded):
                        await context.database.graphs.exhaust(context.scope)
                    context.admission_error = error
                    raise
            else:
                await capture.persist()
        # No await between this observation and the underlying outbound attempt.
        # The broker supplies its own ingress time; never accept a client clock.
        dispatch_at = now()
        if (
            context.foreground
            and not request.url.path.rstrip("/").endswith("/responses/compact")
        ):
            from .performance import evidence, record_dispatch
            record_dispatch(context.database, evidence(
                context.scope.session_id, context.scope.turn_id, "dispatch", dispatch_at,
                broker_received_at=context.broker_received_at or received_at,
                route="broker" if context.broker_received_at else "direct",
                attempt_id=capture.values["id"],
            ))
        dispatched = False
        fallback_model = None
        try:
            if service is not None and not service.remote:
                try:
                    if fallback is None:
                        await service.verify_gateway_model(context.scope)
                    else:
                        await service.verify_gateway_model(context.scope, alias=fallback.model)
                except Exception as error:
                    context.admission_error = error
                    raise
            # Trace context is internal correlation, never a provider header.
            for header in ("traceparent", "tracestate", "baggage"):
                request.headers.pop(header, None)
            if context.scope.graph is not None:
                # Slot acquisition, ledger commit or account refresh may have
                # waited. Recheck the active visit immediately before wire I/O.
                try:
                    async with context.database.sessions() as db:
                        await context.database.authorize_scope(context.scope, db=db)
                        node = await context.database.graphs.authorize(db, context.scope)
                        allowance = await context.database.graphs.remaining_seconds(db, context.scope, node)
                        deadline = asyncio.get_running_loop().time() + allowance
                        from .agent_graph_contracts import AgentNode

                        if isinstance(node, AgentNode):
                            fallback_model = node.fallback_model
                    if asyncio.get_running_loop().time() >= deadline:
                        raise PermissionError("The admitted graph inference deadline expired before dispatch.")
                    timeout = request.extensions.get("timeout", {})
                    request.extensions["timeout"] = {
                        phase: min(timeout[phase], allowance) if isinstance(timeout.get(phase), (int, float)) else allowance
                        for phase in ("connect", "read", "write", "pool")
                    }
                except Exception as error:
                    context.admission_error = error
                    raise
            capture.start_attempt(route)
            dispatched = True
            with trace.use_span(capture.span, record_exception=False, set_status_on_exception=False):
                response = await self.transport.handle_async_request(request)
        except BaseException as error:
            unsent = not dispatched or isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
            if capture.admission is not None:
                capture.admission.unsent = unsent
            capture.values["status"] = "interrupted" if isinstance(error, asyncio.CancelledError) else "failed"
            if unsent and (capture.admission is not None or standalone_replay_fence):
                capture.values.update(status="not_dispatched", coverage_error="not_dispatched")
            try:
                await capture.finish(exhausted=False)
                # The request failed before its body was read; release the hold
                # with the zero bytes actually consumed.
                await settle_graph_output(capture, actual_bytes=0, digest=hashlib.sha256(b"").hexdigest())
            finally:
                try:
                    if capture.admission is not None:
                        from .product_inference import drain
                        await drain(asyncio.create_task(capture.admission.close()))
                finally:
                    capture.end_attempt()
            raise
        if capture.graph_output is not None and hasattr(response, "_content"):
            # A transport that already consumed the body cannot be fenced by
            # ObservedStream; retain the full hold instead of exposing it.
            await response.aclose()
            capture.values["status"] = "failed"
            try:
                await capture.finish(exhausted=False)
            finally:
                try:
                    if capture.admission is not None:
                        from .product_inference import drain
                        await drain(asyncio.create_task(capture.admission.close()))
                finally:
                    capture.end_attempt()
            raise PermissionError("The model response was consumed before output accounting.")
        capture.headers(response)
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = ObservedStream(response.stream, capture)
        if (
            fallback is None and fallback_model is not None and route is not None
            and context.logical_identity is not None and settings is not None
            and settings.inference_acceptance is None and route.protocol == "responses"
            and request.url.path.rstrip("/").endswith("/responses")
        ):
            return await self._try_fallback(request, response, capture, settings, fallback_model)
        return response

    async def _try_fallback(
        self, request: httpx.Request, response: httpx.Response, capture: UsageCapture,
        settings: Settings, model: str,
    ) -> httpx.Response:
        size = response.headers.get("content-length", "")
        if (
            response.status_code not in FALLBACK_REJECTIONS or capture.streaming
            or response.headers.get("content-encoding", "identity").lower() != "identity"
            or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
            or not size.isascii() or not size.isdecimal() or len(size) > 5
            or not 0 < int(size) <= MAX_REJECTION_BYTES
        ):
            return response
        payload = json.loads(request.content)
        # A provider-held conversation cannot be sent to a different route.
        inputs = payload.get("input")
        if (
            payload.get("previous_response_id") or payload.get("conversation")
            or payload.get("disable_fallbacks") is not True
            or type(payload.get("num_retries")) is not int or payload["num_retries"] != 0
            or isinstance(inputs, list) and any(
                isinstance(item, dict) and (
                    item.get("type") in ("item_reference", "compaction") or item.get("encrypted_content")
                ) for item in inputs
            )
        ):
            return response
        error_body = bytearray()
        try:
            async with asyncio.timeout(settings.model_timeout_seconds):
                async for chunk in response.aiter_raw():
                    if len(error_body) + len(chunk) > int(size):
                        raise httpx.ReadError("The model rejection exceeded its declared length.")
                    error_body.extend(chunk)
        finally:
            await response.aclose()
        if len(error_body) != int(size) or not _confirmed_rejection(response.status_code, error_body):
            return httpx.Response(
                response.status_code, headers=response.headers, extensions=response.extensions,
                stream=httpx.ByteStream(bytes(error_body)),
            )

        target = settings.route_for(model)
        payload["model"] = target.model
        payload.pop("reasoning", None)
        payload.pop("reasoning_effort", None)
        payload.pop("thinking", None)
        headers = request.headers.copy()
        for header in ("content-length", "x-litellm-call-id", "x-litellm-spend-logs-metadata"):
            headers.pop(header, None)
        alternate = httpx.Request(
            request.method, request.url, json=payload, headers=headers,
            extensions={**request.extensions, "taskonaut_route": target},
        )
        activity = capture.activity
        attempt = replace(
            activity, requests=activity.requests - 1, latest=None, admission_error=None,
            fallback=FallbackAttempt(model, capture.values["request_key"]),
        )
        # SDK totals describe the returned answer, not the rejected attempt.
        activity.latest = None
        token = INFERENCE_ACTIVITY.set(attempt)
        try:
            return await self.handle_async_request(alternate)
        finally:
            INFERENCE_ACTIVITY.reset(token)
            activity.admission_error = attempt.admission_error

    async def aclose(self) -> None:
        await self.transport.aclose()
