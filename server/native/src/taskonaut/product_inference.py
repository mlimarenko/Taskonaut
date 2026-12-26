"""Product admission around native SDK HTTP requests, never a model loop.

The product's physical-request and cluster-slot limits are retained. A committed
dispatch is a replay barrier, including when its final acknowledgement was lost.
Only proven pre-connect failures may be retried by Temporal. Receipt recovery
never performs inference. No legacy run/model_requests rows are fabricated.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any, Literal, cast, get_args
from uuid import uuid4

import anyio
import httpx2 as httpx
from sqlalchemy import Integer, String, and_, exists, func, or_, select, text
from sqlalchemy.orm import Mapped, mapped_column

from .acceptance_review import selected_review
from .analytics import actual_cost
from .contracts import RunScope
from .inference_budget import MAX_INITIAL_OPERATING_COST_USD, InferenceBudget, StandingInferenceBudget
from .inference_routes import (
    INCLUDED_RESPONSES_FIELDS,
    SUBSCRIPTION_GATEWAY_SCOPE,
    DecisionBound,
    InferenceRoute,
    verified_decision_bound,
)
from .inference_usage import InferenceUsage
from .inference_wire import (
    NonTextInputError,
    validate_decision_headers,
    validate_wire,
    validate_wire_user,
)
from .models import Base, Session, Turn, User, now
from .product_inference_transport import BrokerUpstream

if TYPE_CHECKING:
    from app.config import Settings as ProductSettings

    from .database import Database
    from .inference_usage import UsageCapture

log = logging.getLogger(__name__)
ADMISSION_NOT_RUNNING = "Product inference admission is not running."
ONLY_TEXT_INPUT_PERMITTED = "Only text model input is permitted."
ADMISSION_DEADLINE_EXPIRED = "The inference admission deadline expired."
INFERENCE_AUTHORITY_CHANGED = "Inference authority changed before dispatch."
BUDGET_HELD_BY_REQUESTS = "The inference budget is temporarily held by active requests."

UNSENT_CLEANUP_TIMEOUT_SECONDS = 10.0
BUDGET_HOLD_WAIT_SECONDS = 120.0
BUDGET_HOLD_POLL_SECONDS = 0.25


InferenceDenialBasis = Literal[
    "standing_budget", "budget_holds", "incomplete_coverage", "graph_model_steps",
    "graph_inference_requests", "node_inference_requests", "authority_inference_requests",
    "prior_dispatch", "non_text_input", "catalog_unavailable", "access_denied", "admission_timeout", "other",
]
TRANSPORTED_DENIAL_BASES = frozenset(get_args(InferenceDenialBasis))


def transported_denial_basis(value: object) -> InferenceDenialBasis:
    """Coerce an untrusted broker header value to a finite local category."""
    if isinstance(value, str) and value in TRANSPORTED_DENIAL_BASES:
        return cast(InferenceDenialBasis, value)
    return "other"


_DENIAL_REASONS: dict[str, str] = {
    "The included-only gateway credential is not configured.": "included_credential_missing",
    "Decisions requires a standing budget without a Responses-only qualification.": "decisions_budget_missing",
    "The Decisions cost ceiling lacks an approved amendment.": "decisions_ceiling_unapproved",
    "The Decisions route has no verified bound for this gateway key.": "decisions_bound_missing",
    "The Decisions route has no admitted tariff.": "decisions_tariff_missing",
    "An output-bound Decisions route needs an output tariff.": "decisions_output_tariff_missing",
    "The Decisions route exceeds the admitted output ceiling.": "decisions_output_ceiling_exceeded",
    "An input-only Decisions route requires a free output tariff.": "decisions_input_tariff_invalid",
    "The Decisions input bound exceeds the admitted input ceiling.": "decisions_input_ceiling_exceeded",
    "Product inference requires canonical PostgreSQL admission.": "postgres_required",
    "Distributed native inference requires the separate product broker.": "broker_required",
    ADMISSION_NOT_RUNNING: "admission_not_running",
    "The gateway model availability could not be verified.": "gateway_catalog_unavailable",
    "The model is no longer available to the gateway key.": "model_unavailable",
    "The model/account route is not configured.": "route_not_configured",
    "Native subscription routes cannot be used as gateway routes.": "subscription_route_forbidden",
    "The model gateway credential is not configured.": "gateway_credential_missing",
    "No finite inference policy is configured; model dispatch is disabled.": "budget_disabled",
    "The signed inference qualification policy changed before admission.": "policy_changed",
    "The standing inference budget changed before admission.": "budget_changed",
    "Model capacity policy changed; restart this broker before admitting work.": "capacity_changed",
    "The model/account route changed before admission.": "route_changed",
    "Included-only routes require the Responses endpoint.": "included_endpoint_required",
    "The fallback does not bind an eligible agent request.": "fallback_ineligible",
    "The inference gateway or credential scope changed before admission.": "gateway_or_credential_changed",
    "The native inference request is invalid.": "invalid_request_body",
    "The requested inference model is not currently allowed.": "model_not_allowed",
    "The acceptance reviewer model does not match its admitted selection.": "reviewer_mismatch",
    "The acceptance reviewer reasoning settings are invalid.": "reviewer_reasoning_invalid",
    "The acceptance reviewer reasoning effort does not match its admitted selection.": "reviewer_effort_mismatch",
    "The native request user does not match the admitted actor.": "invalid_wire_user",
    "The native request does not meet the Decisions inference contract.": "decisions_wire_rejected",
    "Included-only routes require an explicit supported reasoning effort.": "included_effort_missing",
    ONLY_TEXT_INPUT_PERMITTED: "non_text_input",
    "The native request does not meet the included-only route window.": "included_window_rejected",
    "The native request does not meet the standing inference budget.": "wire_budget_rejected",
    "The native request does not meet the active acceptance limits.": "acceptance_wire_rejected",
    "Only the product broker can admit inference.": "broker_only",
    "The inference capture predates the standing budget.": "capture_predates_budget",
    "A native activity and original product authority are required.": "activity_authority_missing",
    "A Decisions visit can dispatch only one request.": "decisions_single_request",
    ADMISSION_DEADLINE_EXPIRED: "admission_deadline_expired",
    "The inference turn is no longer available.": "turn_unavailable",
    INFERENCE_AUTHORITY_CHANGED: "authority_changed",
    "The model/account is not permitted for this role.": "role_model_forbidden",
    "Connection access changed before inference dispatch.": "connection_access_changed",
    "The primary inference rejection is not settled.": "primary_rejection_unsettled",
    "Inference turn ancestry is invalid.": "turn_ancestry_invalid",
    "The inference turn predates the standing budget.": "turn_predates_budget",
    "Product graph admission refused; no new model request was dispatched.": "graph_authority_denied",
    "The task has no admitted published graph.": "published_graph_missing",
    "The request is not the admitted structured review.": "structured_review_mismatch",
    "This model activity already dispatched a request. Its paid outcome cannot be replayed.": "prior_dispatch",
    "The finite inference acceptance allowance is exhausted.": "acceptance_allowance_exhausted",
    "The finite inference turn allowance is exhausted.": "turn_allowance_exhausted",
    "This model route has no admitted tariff.": "tariff_missing",
    "The standing inference budget has incomplete coverage.": "incomplete_coverage",
    BUDGET_HELD_BY_REQUESTS: "budget_holds",
    "The standing inference budget is exhausted.": "standing_budget_exhausted",
    "This turn reached its product model request limit.": "turn_limit_reached",
    "The inference policy changed during admission.": "policy_changed_during_admission",
    "The admitted graph inference deadline expired.": "graph_deadline_expired",
    "The admitted inference accounting record is unavailable.": "accounting_record_unavailable",
    "Native broker requests require original product activity authority.": "broker_authority_missing",
    "The native model route is not supported.": "route_unsupported",
    "The native inference authority envelope exceeds its bound.": "envelope_too_large",
    "A valid native broker authority envelope is required.": "envelope_missing",
    "The native broker authority envelope is invalid or expired.": "envelope_invalid",
}
DENIAL_REASON_CODES = frozenset(_DENIAL_REASONS.values()) | {"scope_unauthorized", "other"}


def denial_reason(error: object) -> str:
    """Return a finite static code for known admission denials, never raw text."""
    if not isinstance(error, InferenceAdmissionError):
        return "other"
    message = error.args[0] if len(error.args) == 1 and isinstance(error.args[0], str) else ""
    return _DENIAL_REASONS.get(message, "other")



class InferenceAdmissionError(RuntimeError):
    """Fixed, safe message; no request bodies, SQL values or credentials."""

    def __init__(self, message: str, *, basis: InferenceDenialBasis = "other") -> None:
        super().__init__(message)
        self.basis = basis


class ActiveIncludedWait(InferenceAdmissionError):
    def __init__(self, events: tuple[asyncio.Event, ...], deadline: float | None = None) -> None:
        super().__init__(BUDGET_HELD_BY_REQUESTS, basis="budget_holds")
        self.events = events
        self.deadline = deadline


@dataclass(eq=False, slots=True)
class _AdmissionWaiter:
    """One identity across slot reacquisitions and budget rechecks."""

    slot_ns: int = 0
    included_ns: int = 0
    gate_ns: int = 0
    hold_ns: int = 0


class ProductInferenceRequest(Base):
    """Immutable scope captured before the first possible upstream byte."""

    __tablename__ = "taskonaut_product_inference_requests"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    logical_key: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    turn_id: Mapped[str] = mapped_column(String(36), index=True)
    actor_id: Mapped[str] = mapped_column(String(512), index=True)
    authority_version: Mapped[str] = mapped_column(String(64))
    authority_root_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    authority_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str] = mapped_column(String(200))
    gateway_scope: Mapped[str] = mapped_column(String(64))
    key_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), index=True)
    gateway_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    cost_receipt_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    receipt_key: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    cost_usd: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cost_source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # Worst-case USD reserved at admission. Kept after settlement as audit
    # evidence; the budget counts cost_usd when present and this value otherwise.
    reserved_usd: Mapped[str | None] = mapped_column(String(100), nullable=True)
    budget_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recovery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    recovery_error: Mapped[str | None] = mapped_column(String(50), nullable=True)
    next_attempt_at: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    owner_pid: Mapped[int] = mapped_column(Integer)
    owner_started: Mapped[str] = mapped_column(String(40))

    def gateway_receipt_key(self, receipt_id: str) -> str:
        return hashlib.sha256(f"{self.gateway_scope}/{self.key_hash}/{receipt_id}".encode()).hexdigest()


HISTORICAL_SUBSCRIPTION_PROVIDER = "openai_subscription"
INCLUDED_PROVIDER = "litellm_included"
INCLUDED_COST_SOURCE = "included_only"
INCLUDED_GATEWAY_SCOPE_DOMAIN = b"taskonaut-included-gateway-scope-v1\0"
_INVALID_PRICE = sentinel("_INVALID_PRICE")
_MISSING_PRICE = sentinel("_MISSING_PRICE")


def included_gateway_scope(key_hash: str) -> str:
    """Domain-separated scope digest for an included-only gateway credential."""
    return hashlib.sha256(INCLUDED_GATEWAY_SCOPE_DOMAIN + key_hash.encode("utf-8")).hexdigest()


def included_scope_for_key(key: str) -> tuple[str, str]:
    if not key:
        return "", ""
    from app.security import digest

    key_hash = digest(key)
    return included_gateway_scope(key_hash), key_hash


_LEDGER_IDENTITY = (
    (ProductInferenceRequest.request_key, InferenceUsage.id),
    (ProductInferenceRequest.request_key, InferenceUsage.request_key),
    (ProductInferenceRequest.session_id, InferenceUsage.session_id),
    (ProductInferenceRequest.turn_id, InferenceUsage.turn_id),
    (ProductInferenceRequest.actor_id, InferenceUsage.actor_id),
    (ProductInferenceRequest.model, InferenceUsage.model),
    (ProductInferenceRequest.gateway_scope, InferenceUsage.provider_scope),
)


def _ledger_pair_joined(request: Mapping[str, Any], usage: Mapping[str, Any]) -> bool:
    return all(request.get(r.key) == usage.get(u.key) for r, u in _LEDGER_IDENTITY)


def _included_price(value: Any) -> object:
    if value is None:
        return _MISSING_PRICE
    amount = actual_cost(value, "actual", INCLUDED_COST_SOURCE)
    return _INVALID_PRICE if amount is None else amount


def included_route_pair(request: Mapping[str, Any], usage: Mapping[str, Any]) -> bool:
    """Check route identity, not billing or response delivery."""
    return (
        usage.get("provider") == INCLUDED_PROVIDER
        and _ledger_pair_joined(request, usage)
        and _included_scope(request)
    )


def _included_scope(request: Mapping[str, Any]) -> bool:
    key_hash = request.get("key_hash")
    return (
        isinstance(key_hash, str) and re.fullmatch(r"[0-9a-f]{64}", key_hash) is not None
        and request.get("gateway_scope") == included_gateway_scope(key_hash)
    )


def included_attempt(request: Mapping[str, Any], usage: Mapping[str, Any]) -> bool:
    """Prove a paired included-only attempt without rewriting missing cost."""
    return included_route_pair(request, usage) and _included_receipt(request, usage)


def _included_receipt(request: Mapping[str, Any], usage: Mapping[str, Any]) -> bool:
    if usage.get("coverage_error") is not None:
        return False
    if (
        request.get("cost_source") != INCLUDED_COST_SOURCE
        or usage.get("cost_source") != INCLUDED_COST_SOURCE
    ):
        return False
    statuses = request.get("status"), usage.get("status")
    if statuses == ("unknown", "interrupted"):
        # Only an operator-bound terminal gateway receipt can settle the
        # route after a lost stream. The local response stays interrupted.
        key = request.get("receipt_key")
        return (
            isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) is not None
            and key == usage.get("receipt_key") and bool(request.get("cost_receipt_id"))
            and bool(request.get("finished_at")) and request.get("finished_at") == usage.get("finished_at")
            and request.get("reserved_usd") is None and request.get("cost_usd") is None
            and usage.get("cost_usd") is None and usage.get("cost_status") == "missing"
        )
    if statuses != ("completed", "completed"):
        return False
    request_price = _included_price(request.get("cost_usd"))
    usage_price = _included_price(usage.get("cost_usd"))
    if request_price is _INVALID_PRICE or usage_price is _INVALID_PRICE:
        return False
    if request_price is _MISSING_PRICE:
        if usage_price is not _MISSING_PRICE or usage.get("cost_status") != "missing":
            return False
    elif request_price != 0 or usage_price != 0 or usage.get("cost_status") != "actual":
        return False
    reserved = request.get("reserved_usd")
    if reserved is not None:
        amount = actual_cost(reserved, "actual", "reservation")
        if amount is None or amount != 0:
            return False
    return True


def _active_included_pair(request: Mapping[str, Any], usage: Mapping[str, Any] | None) -> bool:
    """Identify an already joined pending pair for waiting, never for exclusion."""
    if usage is None or usage.get("provider") != INCLUDED_PROVIDER or not _included_scope(request):
        return False
    return (
        request.get("status") == "dispatching"
        and usage.get("status") == "pending"
        and request.get("finished_at") is None and usage.get("finished_at") is None
        and request.get("reserved_usd") is None
        and request.get("cost_usd") is None and request.get("cost_source") is None
        and usage.get("cost_usd") is None and usage.get("cost_source") is None
        and usage.get("cost_status") == "missing"
        and usage.get("coverage_error") is None
    )


def excluded_ledger_attempt(request: Mapping[str, Any], usage: Mapping[str, Any] | None) -> bool:
    """Validate unprojected ledger records before applying the shared exclusion rules."""
    return usage is not None and _ledger_pair_joined(request, usage) and _excluded_pair(request, usage)


def _excluded_pair(request: Mapping[str, Any], usage: Mapping[str, Any]) -> bool:
    provider = usage.get("provider")
    if provider == HISTORICAL_SUBSCRIPTION_PROVIDER:
        return request.get("gateway_scope") == SUBSCRIPTION_GATEWAY_SCOPE
    if provider != INCLUDED_PROVIDER:
        return False
    return _included_scope(request) and _included_receipt(request, usage)


def ledger_settled_cost(
    request: Mapping[str, Any], usage: Mapping[str, Any] | None,
) -> Decimal | None:
    """Conservative settled charge across both paired rows; conflicts never become zero."""
    cost, source = request.get("cost_usd"), request.get("cost_source")
    request_amount = actual_cost(cost, "actual", source)
    if usage is None:
        return request_amount
    usage_status = usage.get("cost_status")
    usage_source = usage.get("cost_source")
    usage_cost = usage.get("cost_usd")
    if (request_amount is not None and usage_status == "actual" and usage_source == source
            and isinstance(cost, str) and cost == usage_cost):
        return request_amount
    usage_amount = actual_cost(
        usage_cost,
        usage_status if isinstance(usage_status, str) else "missing",
        usage_source,
    )
    if usage_amount is None:
        if usage_cost is not None:
            raw = actual_cost(
                usage_cost, "actual", usage_source if isinstance(usage_source, str) else "usage",
            )
            if raw is not None and raw > 0:
                return None
        return request_amount
    if request_amount is None:
        return usage_amount
    return max(request_amount, usage_amount)


async def read_standing_budget(db: Any, budget: InferenceBudget) -> StandingInferenceBudget:
    """Read the same installation-wide ledger for admission and reporting."""
    from .product_billing import exact_sum

    r, u = ProductInferenceRequest, InferenceUsage
    statement = select(
        r.id, r.created_at, r.status, r.reserved_usd, r.cost_usd, r.cost_source,
        r.gateway_scope, r.key_hash, r.cost_receipt_id, r.receipt_key, r.finished_at,
        u.id.is_not(None), u.provider, u.status, u.cost_usd, u.cost_status, u.cost_source,
        u.receipt_key, u.finished_at, u.coverage_error,
    ).outerjoin(u, and_(*(right == left for left, right in _LEDGER_IDENTITY))).where(r.status != "not_dispatched")
    rows = await db.execute(statement)
    settled: list[Decimal] = []
    reservations: list[Decimal] = []
    active_reservations: list[Decimal] = []
    unknown = 0
    excluded = 0
    active_included = []
    for (request_id, created_at, status, reserved, cost, source,
         scope, key_hash, receipt_id, receipt_key, finished_at,
         joined, provider, usage_status, usage_cost, cost_status, usage_source,
         usage_receipt, usage_finished, coverage_error) in rows:
        if budget.since is not None:
            try:
                created = datetime.fromisoformat(created_at)
                if created.tzinfo is None or created.utcoffset() is None:
                    raise ValueError
                if created < budget.since:
                    continue
            except (TypeError, ValueError, OverflowError):
                unknown += 1
                continue
        request = {
            "status": status, "reserved_usd": reserved, "cost_usd": cost, "cost_source": source,
            "gateway_scope": scope, "key_hash": key_hash, "cost_receipt_id": receipt_id,
            "receipt_key": receipt_key, "finished_at": finished_at,
        }
        usage = None if not joined else {
            "provider": provider, "status": usage_status, "cost_usd": usage_cost, "cost_status": cost_status,
            "cost_source": usage_source, "receipt_key": usage_receipt, "finished_at": usage_finished,
            "coverage_error": coverage_error,
        }
        if usage is not None and _excluded_pair(request, usage):
            excluded += 1
            continue
        actual = ledger_settled_cost(request, usage)
        if actual is not None:
            settled.append(actual)
            continue
        hold = actual_cost(reserved, "actual", "reservation")
        if hold is not None and hold > 0:
            reservations.append(hold)
            if status == "dispatching":
                active_reservations.append(hold)
        else:
            unknown += 1
            if _active_included_pair(request, usage):
                active_included.append(request_id)
    settled_total = exact_sum(settled) or Decimal(0)
    held_total = exact_sum(reservations) or Decimal(0)
    active_total = exact_sum(active_reservations) or Decimal(0)
    committed = exact_sum((settled_total, held_total)) or Decimal(0)
    with localcontext() as context:
        context.prec = max(200, len(str(committed)) + len(str(budget.max_cost_usd)) + 10)
        remaining = max(Decimal(0), budget.max_cost_usd - committed)
    exhausted = committed >= budget.max_cost_usd
    quotes = [budget.reservation(tariff.alias) for tariff in budget.tariffs]
    fitting = any(quote is not None and quote <= remaining for quote in quotes)
    reason = ("incomplete_coverage" if unknown else "exhausted" if exhausted
              else "no_fitting_reservation" if not fitting else None)
    standing = StandingInferenceBudget(
        cost_basis="metered_api", excluded_subscription_requests=excluded,
        ceiling_usd=budget.max_cost_usd, settled_usd=settled_total,
        open_reservations_usd=held_total, committed_usd=committed,
        remaining_usd=None if unknown else remaining, coverage="incomplete" if unknown else "complete",
        unknown_dispatched_count=unknown, budget_digest=budget.digest, since=budget.since,
        exhausted=exhausted, admission_blocked=reason is not None, block_reason=reason,
    )
    standing._active_reservations_usd = active_total
    standing._active_included = active_included
    return standing


@dataclass
class Admission:
    service: ProductInferenceService
    id: str
    permit: Any
    capture: UsageCapture
    released: bool = False
    unsent: bool = False
    monitor: asyncio.Task[None] | None = None
    owner: asyncio.Task[Any] | None = None
    included_done: asyncio.Event | None = None

    async def close(self) -> None:
        if self.released:
            return
        self.released = True
        if self.included_done is not None:
            if self.service.active_included.get(self.id) is self.included_done:
                del self.service.active_included[self.id]
                for closed in self.service.closing_during_read.values():
                    closed[self.id] = self.included_done
            self.included_done.set()
        if self.owner is not None:
            self.service.active.discard(self.owner)
        if self.monitor is not None:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        await self.service.slots.release_async(self.permit)


async def drain(task: asyncio.Task[Any]) -> Any:
    """Let accounting/slot cleanup finish even when its caller is cancelled."""
    cancelled = False
    # ASGI middleware uses level cancellation. Without an AnyIO shield every
    # await is immediately cancelled again, including SQL cleanup and this loop.
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class ProductInferenceService:
    def __init__(self, database: Database, settings: ProductSettings, store: Any):
        # Store is the lazy canonical proxy. Do not touch it before start().
        self.database, self.settings, self.store = database, settings, store
        self.slots: Any = None
        self.recovery: Any = None
        self.started = False
        self.active: set[asyncio.Task[Any]] = set()
        self.active_included: dict[str, asyncio.Event] = {}
        self.included_waiters: set[_AdmissionWaiter] = set()
        self.included_gate = asyncio.Event()
        self.included_gate.set()
        self.closing_during_read: dict[str, dict[str, asyncio.Event]] = {}
        self.upstream: BrokerUpstream | None = None

    @property
    def remote(self) -> bool:
        return self.settings.taskonaut_separate_broker and self.settings.taskonaut_runtime_role != "broker"

    @classmethod
    def from_runtime(cls, runtime: Any) -> ProductInferenceService:
        if runtime.product_identity is None or runtime.product_settings is None:
            raise ValueError("Product inference requires canonical product authority and settings.")
        return cls(runtime.database, runtime.product_settings, runtime.product_store)

    def scope(self) -> tuple[str, str]:
        # Exact existing normalization/hash semantics; never current-key backfill.
        from app.security import digest
        from app.spend import gateway_scope

        return (
            gateway_scope(self.settings.litellm_api_base),
            digest(self.settings.litellm_api_key) if self.settings.litellm_api_key else "",
        )

    def route_scope(self, route: InferenceRoute) -> tuple[str, str]:
        if getattr(route, "included_only", False):
            gateway, key_hash = included_scope_for_key(self.settings.litellm_included_api_key)
            if not key_hash and not self.remote:
                raise InferenceAdmissionError("The included-only gateway credential is not configured.")
            return gateway, key_hash
        return self.scope()

    def decision_bound(self, route: InferenceRoute) -> DecisionBound:
        settings = self.database.settings
        budget = settings.inference_budget
        if budget is None or settings.inference_acceptance is not None:
            raise InferenceAdmissionError("Decisions requires a standing budget without a Responses-only qualification.")
        if budget.max_cost_usd > MAX_INITIAL_OPERATING_COST_USD:
            from .deployment_config import InstallationError, read_state, validate_operating_budget

            try:
                root = settings.installation_root
                if root is None:
                    raise ValueError
                state = read_state({"DATA_DIR": str(root)})
                validate_operating_budget(budget, state)
                if not state or not state.get("operating_inference_grant_history"):
                    raise ValueError
            except (AttributeError, InstallationError, TypeError, ValueError):
                raise InferenceAdmissionError("The Decisions cost ceiling lacks an approved amendment.") from None
        claimed = route.decision_bound
        gateway, key_hash = self.scope()
        try:
            if self.remote and not key_hash:
                # Only the broker has the virtual key in a split installation.
                # Its admission verifies the key before forwarding this request.
                if route.protocol != "decisions" or claimed is None or not hmac.compare_digest(claimed.gateway_sha256, gateway):
                    raise ValueError
                bound = claimed
            else:
                bound = verified_decision_bound(route, gateway_sha256=gateway, key_sha256=key_hash)
        except ValueError:
            raise InferenceAdmissionError("The Decisions route has no verified bound for this gateway key.") from None
        tariff = budget.tariff(route.alias)
        if tariff is None:
            raise InferenceAdmissionError("The Decisions route has no admitted tariff.")
        if bound.max_output_tokens is not None:
            # An output-priced route keeps the installation's strict limiter.
            if tariff.output_usd_per_million <= 0:
                raise InferenceAdmissionError("An output-bound Decisions route needs an output tariff.")
            if budget.output_limit is not None and bound.max_output_tokens > budget.output_limit:
                raise InferenceAdmissionError("The Decisions route exceeds the admitted output ceiling.")
        else:
            # A free-output provider can only reserve its documented input side.
            # A non-zero output tariff would leave real spend unbounded.
            if tariff.output_usd_per_million != 0:
                raise InferenceAdmissionError("An input-only Decisions route requires a free output tariff.")
            if bound.max_input_tokens is None or (
                budget.max_input_tokens is not None and bound.max_input_tokens > budget.max_input_tokens
            ):
                raise InferenceAdmissionError("The Decisions input bound exceeds the admitted input ceiling.")
        return bound

    async def start(self) -> None:
        from app.model_slots import PostgresModelSlots

        from .product_inference_recovery import ProductInferenceRecovery

        if self.started:
            return
        if not self.database.settings.postgres_url or self.database.product_identity is None:
            raise InferenceAdmissionError("Product inference requires canonical PostgreSQL admission.")
        if self.settings.taskonaut_runtime_role != "standalone" and not self.settings.taskonaut_separate_broker:
            raise InferenceAdmissionError("Distributed native inference requires the separate product broker.")
        if self.remote:
            self.started = True
            return
        self.slots = PostgresModelSlots(self.settings.max_concurrent_model_requests, self.store.database)
        await asyncio.to_thread(self.slots.check)
        self.recovery = ProductInferenceRecovery(self)
        self.upstream = BrokerUpstream(self.slots.capacity)
        self.started = True
        # A split broker can serve before it owns the maintenance singleton.
        if self.settings.taskonaut_runtime_role == "standalone":
            self.recovery.start()

    async def close(self) -> None:
        self.started = False
        if self.recovery is not None:
            await self.recovery.close()
        tasks = tuple(task for task in self.active if not task.done())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self.upstream is not None:
                await drain(asyncio.create_task(self.upstream.aclose()))
                self.upstream = None
        finally:
            if self.slots is not None:
                await asyncio.to_thread(self.slots.close)
                self.slots = None

    def upstream_client(self) -> httpx.AsyncClient:
        if not self.started or self.upstream is None:
            raise InferenceAdmissionError(ADMISSION_NOT_RUNNING)
        return self.upstream.client(self.database.settings.model_timeout_seconds)

    async def verify_gateway_model(self, scope: RunScope, *, alias: str | None = None) -> None:
        from pydantic import SecretStr

        from .gateway_catalog import GatewayCatalogError, fetch_gateway_models

        route = self.model_route(scope, alias=alias)
        key = self.settings.litellm_included_api_key if getattr(route, "included_only", False) else self.settings.litellm_api_key
        try:
            models = await fetch_gateway_models(
                self.settings.litellm_api_base, SecretStr(key),
            )
        except GatewayCatalogError:
            raise InferenceAdmissionError(
                "The gateway model availability could not be verified.", basis="catalog_unavailable",
            ) from None
        if route.model not in models:
            raise InferenceAdmissionError("The model is no longer available to the gateway key.", basis="access_denied")

    def model_route(self, scope: RunScope, *, alias: str | None = None) -> InferenceRoute:
        try:
            route = self.database.settings.route_for(scope.model if alias is None else alias)
        except ValueError:
            raise InferenceAdmissionError("The model/account route is not configured.") from None
        if route.transport != "litellm":
            raise InferenceAdmissionError("Native subscription routes cannot be used as gateway routes.")
        return route

    def upstream_request(
        self, client: httpx.AsyncClient, route: str, content: bytes, scope: RunScope,
    ) -> httpx.Request:
        selected = self.model_route(scope)
        credential = (
            self.settings.litellm_included_api_key if getattr(selected, "included_only", False)
            else self.settings.litellm_api_key
        )
        if not credential:
            raise InferenceAdmissionError("The model gateway credential is not configured.")
        base = self.settings.litellm_api_base.rstrip("/")
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity",
                   "Authorization": "Bearer " + credential}
        from .inference_usage import INFERENCE_ACTIVITY
        activity = INFERENCE_ACTIVITY.get()
        extensions: dict[str, Any] = {"taskonaut_route": selected}
        if activity is not None and activity.acceptance_policy_verified:
            extensions["taskonaut_acceptance_policy_digest"] = activity.acceptance_policy_digest
        if activity is not None and activity.budget_verified:
            extensions["taskonaut_budget_digest"] = activity.budget_digest
        return client.build_request(
            "POST", base + "/" + route, content=content, headers=headers,
            extensions=extensions,
        )

    def validate_request(self, request: httpx.Request, capture: UsageCapture) -> tuple[str, str]:
        policy = self.database.settings.inference_acceptance
        digest = policy.policy_digest if policy is not None else None
        budget = self.database.settings.inference_budget
        budget_digest = budget.digest if budget is not None else None
        if self.database.settings.product_mode == "existing" and budget is None and policy is None:
            raise InferenceAdmissionError(
                "No finite inference policy is configured; model dispatch is disabled."
            )
        if capture.acceptance_policy_digest != digest or (
            "taskonaut_acceptance_policy_digest" in request.extensions
            and request.extensions["taskonaut_acceptance_policy_digest"] != capture.acceptance_policy_digest
        ) or (capture.activity.acceptance_policy_verified and "taskonaut_acceptance_policy_digest" not in request.extensions):
            raise InferenceAdmissionError("The signed inference qualification policy changed before admission.")
        if capture.budget_digest != budget_digest or (
            "taskonaut_budget_digest" in request.extensions
            and request.extensions["taskonaut_budget_digest"] != capture.budget_digest
        ) or (capture.activity.budget_verified and "taskonaut_budget_digest" not in request.extensions):
            raise InferenceAdmissionError("The standing inference budget changed before admission.")
        if not self.started or (not self.remote and self.slots is None):
            raise InferenceAdmissionError(ADMISSION_NOT_RUNNING)
        if not self.remote and self.slots.capacity != self.settings.max_concurrent_model_requests:
            raise InferenceAdmissionError("Model capacity policy changed; restart this broker before admitting work.")
        fallback, scope = capture.activity.fallback, capture.activity.scope
        review = selected_review(scope)
        selected_route = self.model_route(scope, alias=fallback.model) if fallback else self.model_route(scope)
        protocol = selected_route.protocol
        if request.extensions.get("taskonaut_route", selected_route).authority_identity != selected_route.authority_identity:
            raise InferenceAdmissionError("The model/account route changed before admission.")
        base = self.settings.litellm_api_base.rstrip("/")
        expected = httpx.URL(base + "/")
        target = request.url
        if getattr(selected_route, "included_only", False) and target.path != expected.path + "responses":
            raise InferenceAdmissionError("Included-only routes require the Responses endpoint.")
        route_credential = (
            self.settings.litellm_included_api_key if getattr(selected_route, "included_only", False)
            else self.settings.litellm_api_key
        )
        operations = (
            ("decisions",) if protocol == "decisions"
            else ("responses", "responses/compact", "chat/completions")
        )
        routes = {expected.path + part for part in operations}
        reviewer_fallback = (
            review is not None and review.fallback is not None
            and fallback is not None and fallback.model == review.fallback.model
        )
        if fallback is not None and (
            self.remote or policy is not None or (scope.graph is None and not reviewer_fallback)
            or protocol != "responses" or target.path != expected.path + "responses"
        ):
            raise InferenceAdmissionError("The fallback does not bind an eligible agent request.")
        if (
            (target.scheme, target.host, target.port) != (expected.scheme, expected.host, expected.port)
            or target.path not in routes or target.query
            or (not self.remote and (
                not route_credential
                or not hmac.compare_digest(
                    request.headers.get("authorization", ""),
                    "Bearer " + route_credential,
                )
            ))
        ):
            raise InferenceAdmissionError("The inference gateway or credential scope changed before admission.")
        decision_bound = self.decision_bound(selected_route) if protocol == "decisions" else None
        allowed = set(self.database.settings.models)
        try:
            body = json.loads(request.content)
            selected = body.get("model") if isinstance(body, dict) else None
        except (ValueError, RecursionError, httpx.RequestNotRead):
            raise InferenceAdmissionError("The native inference request is invalid.") from None
        if (
            not isinstance(selected, str) or selected != selected_route.model
            or selected_route.alias != capture.values["model"] or selected_route.alias not in allowed
        ):
            raise InferenceAdmissionError("The requested inference model is not currently allowed.")
        if review is not None and protocol == "responses":
            expected_selection = review.fallback if fallback is not None else review.primary
            if expected_selection is None or selected_route.alias != expected_selection.model:
                raise InferenceAdmissionError("The acceptance reviewer model does not match its admitted selection.")
            reasoning = body.get("reasoning") if isinstance(body, dict) else None
            if reasoning is not None and not isinstance(reasoning, dict):
                raise InferenceAdmissionError("The acceptance reviewer reasoning settings are invalid.")
            if expected_selection.effort is None:
                effort_matches = reasoning is None or "effort" not in reasoning
            else:
                effort_matches = (
                    isinstance(reasoning, dict) and reasoning.get("effort") == expected_selection.effort.value
                )
            if not isinstance(body, dict) or "reasoning_effort" in body or not effort_matches:
                raise InferenceAdmissionError(
                    "The acceptance reviewer reasoning effort does not match its admitted selection."
                )
        if "user" in body:
            try:
                validate_wire_user(body, capture.activity.scope.actor_id)
            except (TypeError, ValueError):
                raise InferenceAdmissionError(
                    "The native request user does not match the admitted actor."
                ) from None
        if protocol == "decisions":
            assert decision_bound is not None and budget is not None
            try:
                validate_decision_headers(request.headers)
                budget.validate_decision_wire(
                    selected_route.alias, body, len(request.content),
                    input_tokens=decision_bound.max_input_tokens,
                    output_tokens=decision_bound.max_output_tokens,
                )
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError(
                    "The native request does not meet the Decisions inference contract."
                ) from None
        elif getattr(selected_route, "included_only", False):
            native = selected_route.native_window
            assert native is not None
            reasoning = body.get("reasoning") if isinstance(body, dict) else None
            effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
            allowed_efforts = {
                item.value for item in selected_route.supported_efforts or ()
            }
            try:
                if not isinstance(body, dict):
                    raise TypeError
                if not set(body) <= INCLUDED_RESPONSES_FIELDS:
                    raise ValueError
                if "input" not in body or not isinstance(body["input"], (str, list)):
                    raise ValueError
                metadata = body.get("metadata")
                if metadata is not None and (
                    not isinstance(metadata, dict)
                    or any(
                        not isinstance(key, str) or not isinstance(value, str)
                        or key.startswith(("taskonaut_", "litellm_"))
                        for key, value in metadata.items()
                    )
                ):
                    raise ValueError
                inputs = body["input"] if isinstance(body["input"], list) else []
                if any(
                    isinstance(item, dict) and item.get("type") == "reasoning"
                    and item.get("encrypted_content")
                    for item in inputs
                ):
                    raise ValueError
                if not isinstance(reasoning, dict):
                    raise TypeError
                if not isinstance(effort, str) or effort not in allowed_efforts:
                    raise InferenceAdmissionError(
                        "Included-only routes require an explicit supported reasoning effort."
                    )
                validate_wire(body, output_limit=None, native_output=native.output_tokens,
                              allow_images=selected_route.supports_images)
            except InferenceAdmissionError:
                raise
            except NonTextInputError:
                raise InferenceAdmissionError(ONLY_TEXT_INPUT_PERMITTED, basis="non_text_input") from None
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError(
                    "The native request does not meet the included-only route window."
                ) from None
        elif budget is not None:
            try:
                budget.validate_wire(selected_route.alias, body, allow_images=selected_route.supports_images)
            except NonTextInputError:
                raise InferenceAdmissionError(ONLY_TEXT_INPUT_PERMITTED, basis="non_text_input") from None
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError(
                    "The native request does not meet the standing inference budget."
                ) from None
        if policy := self.database.settings.inference_acceptance:
            try:
                if protocol != "responses" or target.path != expected.path + "responses":
                    raise ValueError("Acceptance requires its selected Responses route.")
                policy.validate_wire(selected_route.alias, body, len(request.content), capture.values["created_at"],
                                     allow_images=selected_route.supports_images)
            except NonTextInputError:
                raise InferenceAdmissionError(ONLY_TEXT_INPUT_PERMITTED, basis="non_text_input") from None
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError("The native request does not meet the active acceptance limits.") from None
        return self.route_scope(selected_route)

    async def admit(self, request: httpx.Request, capture: UsageCapture) -> Admission:
        loop = asyncio.get_running_loop()
        monetary_deadline = loop.time() + BUDGET_HOLD_WAIT_SECONDS
        request_deadline = loop.time() + self.database.settings.model_timeout_seconds
        token = _AdmissionWaiter()
        span = self.database.tracer.start_span("taskonaut.inference.admission", attributes={
            "taskonaut.usage.request_key": capture.values.get("request_key"),
        })

        def release_waiter() -> None:
            if token in self.included_waiters:
                self.included_waiters.remove(token)
                if not self.included_waiters:
                    self.included_gate.set()

        try:
            while True:
                try:
                    return await self._admit_once(request, capture, token, request_deadline)
                except InferenceAdmissionError as error:
                    if error.basis != "budget_holds":
                        raise
                    if not isinstance(error, ActiveIncludedWait):
                        release_waiter()
                        remaining = min(monetary_deadline, request_deadline) - loop.time()
                        if remaining <= 0:
                            raise
                        started = time.perf_counter_ns()
                        try:
                            await asyncio.sleep(min(BUDGET_HOLD_POLL_SECONDS, remaining))
                        finally:
                            token.hold_ns += time.perf_counter_ns() - started
                        continue
                    if error.deadline is not None:
                        request_deadline = min(request_deadline, error.deadline)
                    remaining = request_deadline - loop.time()
                    if remaining <= 0:
                        raise
                    waiters = [asyncio.create_task(event.wait()) for event in error.events]
                    started = time.perf_counter_ns()
                    try:
                        done, _ = await asyncio.wait(waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                        if not done:
                            raise
                    finally:
                        elapsed = time.perf_counter_ns() - started
                        if error.events == (self.included_gate,):
                            token.gate_ns += elapsed
                        else:
                            token.included_ns += elapsed
                        for waiter in waiters:
                            waiter.cancel()
                        await asyncio.gather(*waiters, return_exceptions=True)
                    if loop.time() >= request_deadline:
                        raise
        finally:
            release_waiter()
            span.set_attributes({
                "taskonaut.inference.slot_us": token.slot_ns // 1000,
                "taskonaut.inference.included_wait_us": token.included_ns // 1000,
                "taskonaut.inference.gate_us": token.gate_ns // 1000,
                "taskonaut.inference.hold_us": token.hold_ns // 1000,
            })
            span.end()

    async def _admit_once(
        self, request: httpx.Request, capture: UsageCapture, token: _AdmissionWaiter, deadline: float,
    ) -> Admission:
        from .agent_graph_service import GraphBudgetExceeded

        if self.remote:
            raise InferenceAdmissionError("Only the product broker can admit inference.")
        gateway, key_hash = self.validate_request(request, capture)
        activity, scope = capture.activity, capture.activity.scope
        fallback = activity.fallback
        selected_route = self.model_route(scope, alias=fallback.model) if fallback else self.model_route(scope)
        protocol = selected_route.protocol
        budget = self.database.settings.inference_budget
        if budget is not None and budget.since is not None:
            try:
                captured = datetime.fromisoformat(capture.values["created_at"])
                if captured.tzinfo is None or captured < budget.since:
                    raise ValueError
            except (KeyError, TypeError, ValueError, OverflowError):
                raise InferenceAdmissionError("The inference capture predates the standing budget.") from None
        if not activity.logical_identity or scope.product_grant is None:
            raise InferenceAdmissionError("A native activity and original product authority are required.")
        logical_identity = activity.logical_identity
        if protocol == "decisions" and scope.graph is not None:
            if activity.requests != 1:
                raise InferenceAdmissionError("A Decisions visit can dispatch only one request.")
            # A different worker attempt cannot pay again for the same graph visit.
            logical_identity = f"decisions/{scope.graph.run_id}/{scope.graph.visit}"
        primary_key = hashlib.sha256(f"{logical_identity}/{activity.requests}".encode()).hexdigest()
        logical_key = primary_key
        if fallback is not None:
            # The replay barrier stays per physical attempt; admit_inference
            # derives the fallback's graph reservation identity itself.
            logical_key = hashlib.sha256(
                f"{logical_identity}/fallback/{activity.requests}/{activity.requests}".encode()
            ).hexdigest()
        request_id = str(uuid4())  # Allocated before any cancellable admission I/O.
        graph_deadline: float | None = None
        started = time.perf_counter_ns()
        timeout = asyncio.timeout_at(deadline)
        try:
            async with timeout:
                permit = await self.slots.acquire()
        except TimeoutError:
            if not timeout.expired():
                raise
            raise InferenceAdmissionError(ADMISSION_DEADLINE_EXPIRED, basis="admission_timeout") from None
        finally:
            token.slot_ns += time.perf_counter_ns() - started
        admission = Admission(self, request_id, permit, capture)
        try:
            owner_pid, owner_started = await asyncio.to_thread(self.slots.ownership)
            async with self.database.sessions.begin() as db:
                # Reuse canonical account/role fencing in this exact transaction.
                turn = await db.get(Turn, scope.turn_id)
                if turn is None:
                    raise InferenceAdmissionError("The inference turn is no longer available.")
                await self.database._check_product_turn(db, turn, scope.product_grant)
                # Stop and admission serialize on the same session row.
                session = await db.scalar(select(Session).where(
                    Session.id == scope.session_id,
                ).with_for_update())
                await db.refresh(turn)
                actor = await db.get(User, scope.actor_id)
                if session is None or actor is None:
                    raise InferenceAdmissionError(INFERENCE_AUTHORITY_CHANGED, basis="access_denied")
                try:
                    selected_route.authorize(actor.role)
                except PermissionError:
                    raise InferenceAdmissionError(
                        "The model/account is not permitted for this role.", basis="access_denied",
                    ) from None
                if (
                    session.deleted or session.status != "running"
                    or session.active_turn != turn.id or turn.status != "running"
                    or turn.actor_id != scope.actor_id or turn.session_id != scope.session_id
                    or not actor.enabled
                    or (session.visibility == "private" and session.owner_id != actor.id)
                ):
                    raise InferenceAdmissionError(INFERENCE_AUTHORITY_CHANGED, basis="access_denied")
                grants = await self.database.scope_grants(db, scope, session)
                if [(g.id, g.revision) for g in grants] != [(g.id, g.revision) for g in scope.grants]:
                    raise InferenceAdmissionError("Connection access changed before inference dispatch.", basis="access_denied")
                from .agent_graph_models import AgentGraphAdmission
                graph_admission = await db.get(AgentGraphAdmission, scope.turn_id)
                if fallback is not None:
                    primary_route = self.model_route(scope)
                    if getattr(primary_route, "included_only", False) != getattr(
                        selected_route, "included_only", False,
                    ):
                        primary_gateway, primary_key_hash = self.route_scope(primary_route)
                    else:
                        primary_gateway, primary_key_hash = gateway, key_hash
                    rejected = await db.scalar(select(ProductInferenceRequest.id).where(
                        ProductInferenceRequest.request_key == fallback.rejected_request_key,
                        ProductInferenceRequest.logical_key == primary_key,
                        or_(
                            ProductInferenceRequest.status == "failed",
                            and_(
                                ProductInferenceRequest.status == "not_dispatched",
                                exists(select(InferenceUsage.id).where(
                                    InferenceUsage.id == ProductInferenceRequest.request_key,
                                    InferenceUsage.request_key == ProductInferenceRequest.request_key,
                                    InferenceUsage.session_id == ProductInferenceRequest.session_id,
                                    InferenceUsage.turn_id == ProductInferenceRequest.turn_id,
                                    InferenceUsage.actor_id == ProductInferenceRequest.actor_id,
                                    InferenceUsage.model == ProductInferenceRequest.model,
                                    InferenceUsage.provider_scope == ProductInferenceRequest.gateway_scope,
                                    InferenceUsage.status == "failed",
                                    InferenceUsage.coverage_error == "not_dispatched",
                                )),
                            ),
                        ),
                        ProductInferenceRequest.finished_at.is_not(None),
                        ProductInferenceRequest.model == scope.model,
                        ProductInferenceRequest.turn_id == scope.turn_id,
                        ProductInferenceRequest.session_id == scope.session_id,
                        ProductInferenceRequest.actor_id == scope.actor_id,
                        ProductInferenceRequest.gateway_scope == primary_gateway,
                        ProductInferenceRequest.key_hash == primary_key_hash,
                    ))
                    if rejected is None:
                        raise InferenceAdmissionError("The primary inference rejection is not settled.")
                if budget is not None and budget.since is not None:
                    # Resumed graph turns inherit their root's authority; a new
                    # conversation turn with no parent remains independent.
                    pending = [turn.id]
                    if graph_admission is not None:
                        pending.append(graph_admission.root_turn_id)
                    checked = set()
                    for identity in pending:
                        chain = set()
                        while identity is not None and identity not in checked:
                            if identity in chain or len(chain) >= 256:
                                raise InferenceAdmissionError("Inference turn ancestry is invalid.")
                            chain.add(identity)
                            ancestor = turn if identity == turn.id else await db.get(Turn, identity)
                            try:
                                if ancestor is None:
                                    raise ValueError
                                created = datetime.fromisoformat(ancestor.created_at)
                                if created.tzinfo is None or created < budget.since:
                                    raise ValueError
                            except (AttributeError, TypeError, ValueError, OverflowError):
                                raise InferenceAdmissionError("The inference turn predates the standing budget.") from None
                            identity = ancestor.parent_turn
                        checked.update(chain)
                if graph_admission is not None or scope.graph is not None:
                    try:
                        capture.graph_output = await self.database.graphs.admit_inference(
                            db, scope, json.loads(request.content), capture.values,
                            logical_identity=logical_identity,
                            fingerprint=hashlib.sha256(request.content).hexdigest(),
                            fallback=fallback,
                            request_ordinal=activity.requests,
                            responses=protocol == "responses" and request.url.path.endswith("/responses"),
                        )
                        node = await self.database.graphs.authorize(db, scope)
                        graph_remaining = await self.database.graphs.remaining_seconds(db, scope, node)
                        graph_deadline = asyncio.get_running_loop().time() + graph_remaining
                    except GraphBudgetExceeded as error:
                        raise InferenceAdmissionError(
                            "Product graph admission refused; no new model request was dispatched.",
                            basis="graph_model_steps" if error.resource == "model_steps" else error.resource,
                        ) from error
                    except PermissionError as error:
                        raise InferenceAdmissionError(str(error)) from error
                else:
                    # Only the host-assigned, separately isolated reviewer may
                    # use the non-task system path. A label is not a role grant.
                    dispatch = await self.database.acceptance.authorize_reviewer(db, scope)
                    if scope.acceptance_review_id is None or dispatch is None:
                        raise InferenceAdmissionError("The task has no admitted published graph.")
                    if protocol == "decisions":
                        try:
                            await self.database.acceptance.authorize_review_decision(
                                db, scope, dispatch, json.loads(request.content), logical_identity, activity.requests,
                            )
                        except (PermissionError, ValueError) as error:
                            raise InferenceAdmissionError("The request is not the admitted structured review.") from error
                prior = await db.scalar(select(ProductInferenceRequest.id).where(
                    ProductInferenceRequest.logical_key == logical_key,
                    ProductInferenceRequest.status != "not_dispatched",
                ).limit(1))
                if prior is not None:
                    raise InferenceAdmissionError(
                        "This model activity already dispatched a request. Its paid outcome cannot be replayed.",
                        basis="prior_dispatch",
                    )
                decision = self.decision_bound(selected_route) if protocol == "decisions" else None
                included_only = getattr(selected_route, "included_only", False)
                if budget is None or included_only:
                    reservation = None
                elif decision is not None:
                    reservation = budget.reservation(
                        capture.values["model"],
                        input_tokens=decision.max_input_tokens,
                        output_tokens=decision.max_output_tokens if decision.max_output_tokens is not None else 0,
                    )
                else:
                    reservation = budget.reservation(capture.values["model"])
                if policy := self.database.settings.inference_acceptance:
                    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"), {
                        "scope": f"taskonaut-inference-acceptance/{gateway}/{key_hash}",
                    })
                    reserved = await db.scalar(select(func.count()).select_from(ProductInferenceRequest).where(
                        ProductInferenceRequest.gateway_scope == gateway,
                        ProductInferenceRequest.key_hash == key_hash,
                        ProductInferenceRequest.created_at >= policy.started_at.astimezone(UTC).isoformat(),
                        ProductInferenceRequest.status != "not_dispatched",
                    ))
                    if (reserved or 0) >= policy.request_limit:
                        raise InferenceAdmissionError("The finite inference acceptance allowance is exhausted.")
                    if policy.turn_request_limit is not None:
                        turn_reserved = await db.scalar(select(func.count()).select_from(ProductInferenceRequest).where(
                            ProductInferenceRequest.turn_id == scope.turn_id,
                            ProductInferenceRequest.status != "not_dispatched",
                        ))
                        if (turn_reserved or 0) >= policy.turn_request_limit:
                            raise InferenceAdmissionError("The finite inference turn allowance is exhausted.")
                # The standing budget serializes every metered route on one ledger lock.
                # Settled cost wins; an unsettled dispatch keeps its full
                # worst-case reservation, so failed or unpriced requests are not
                # refunded and cannot silently reset the allowance.
                if budget is not None and not included_only:
                    if reservation is None:
                        raise InferenceAdmissionError("This model route has no admitted tariff.")
                    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"), {
                        "scope": "taskonaut-inference-budget",
                    })
                    # A stream can start and finish while the SQL snapshot is in flight.
                    closed: dict[str, asyncio.Event] = {}
                    self.closing_during_read[request_id] = closed
                    try:
                        standing = await read_standing_budget(db, budget)
                    finally:
                        del self.closing_during_read[request_id]
                    if standing.coverage == "incomplete":
                        if standing.unknown_dispatched_count == len(standing._active_included):
                            events = tuple(
                                self.active_included.get(key) or closed.get(key)
                                for key in standing._active_included
                            )
                            if events and all(event is not None for event in events):
                                # Close the gate before yielding to transaction cleanup.
                                # Included admissions already in flight check it before publication.
                                if token not in self.included_waiters:
                                    self.included_waiters.add(token)
                                    self.included_gate.clear()
                                raise ActiveIncludedWait(cast(tuple[asyncio.Event, ...], events), graph_deadline)
                        raise InferenceAdmissionError(
                            "The standing inference budget has incomplete coverage.",
                            basis="incomplete_coverage",
                        )
                    if standing.remaining_usd is None or reservation > standing.remaining_usd:
                        from .product_billing import exact_sum

                        if standing.remaining_usd is not None and reservation <= (
                            exact_sum((standing.ceiling_usd, standing.committed_usd.copy_negate(),
                                       standing._active_reservations_usd)) or Decimal(0)
                        ):
                            raise InferenceAdmissionError(
                                BUDGET_HELD_BY_REQUESTS,
                                basis="budget_holds",
                            )
                        raise InferenceAdmissionError(
                            "The standing inference budget is exhausted.", basis="standing_budget",
                        )
                lineage = select(AgentGraphAdmission.turn_id).where(
                    AgentGraphAdmission.root_turn_id == scope.graph.run_id,
                ) if scope.graph is not None else select(Turn.id).where(Turn.id == turn.id)
                count = await db.scalar(select(func.count()).select_from(ProductInferenceRequest).where(
                    ProductInferenceRequest.turn_id.in_(lineage),
                ))
                if self.settings.max_agent_iterations and (count or 0) >= self.settings.max_agent_iterations * 3:
                    raise InferenceAdmissionError("This turn reached its product model request limit.")
                # A runtime settings/key change while waiting cannot bind another scope.
                if self.validate_request(request, capture) != (gateway, key_hash):
                    raise InferenceAdmissionError("The inference policy changed during admission.")
                admission_deadline = min(deadline, graph_deadline) if graph_deadline is not None else deadline
                if asyncio.get_running_loop().time() >= admission_deadline:
                    raise InferenceAdmissionError(ADMISSION_DEADLINE_EXPIRED, basis="admission_timeout")
                if included_only and self.included_waiters:
                    raise ActiveIncludedWait((self.included_gate,), graph_deadline)
                capture.values["provider"] = INCLUDED_PROVIDER if included_only else "litellm"
                capture.values["provider_scope"] = gateway
                capture.values["model"] = selected_route.alias
                if included_only:
                    admission.included_done = asyncio.Event()
                    self.active_included[request_id] = admission.included_done
                db.add(ProductInferenceRequest(
                    id=request_id, request_key=capture.values["request_key"], logical_key=logical_key,
                    session_id=scope.session_id, turn_id=scope.turn_id, actor_id=scope.actor_id,
                    authority_version=scope.product_grant.authority_version,
                    authority_root_id=scope.graph.run_id if scope.graph and getattr(scope, "authority_id", None) else None,
                    authority_id=getattr(scope, "authority_id", None),
                    model=capture.values["model"], gateway_scope=gateway, key_hash=key_hash,
                    status="dispatching", created_at=capture.values["created_at"],
                    reserved_usd=str(reservation) if reservation is not None else None,
                    budget_digest=budget.digest if budget is not None else None,
                    next_attempt_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat()
                    if capture.values["provider"] == "litellm" else None,
                    owner_pid=owner_pid, owner_started=owner_started,
                ))
                db.add(InferenceUsage(**capture.values))
            if asyncio.get_running_loop().time() >= admission_deadline:
                raise InferenceAdmissionError(ADMISSION_DEADLINE_EXPIRED, basis="admission_timeout")
            # These server-owned headers carry only the allocated request ID.
            if capture.values["provider"] in {"litellm", INCLUDED_PROVIDER}:
                request.headers["x-litellm-call-id"] = request_id
                request.headers["x-litellm-spend-logs-metadata"] = json.dumps({"taskonaut_request_id": request_id})
            capture.admission = admission
            current = asyncio.current_task()
            assert current is not None
            self.active.add(current)
            admission.owner = current
            current.add_done_callback(self.active.discard)
            admission.monitor = asyncio.create_task(self._monitor(current, graph_deadline))
            return admission
        except BaseException as error:
            # admit() never performs HTTP. Even a lost commit acknowledgement
            # here is known-unsent. Best-effort evidence may clear ONLY this
            # allocated request; if SQL is unavailable its barrier stays intact.
            async def cleanup() -> None:
                try:
                    await self.not_dispatched(request_id)
                finally:
                    await admission.close()
            await drain(asyncio.create_task(cleanup()))
            if isinstance(error, GraphBudgetExceeded) or isinstance(error.__cause__, GraphBudgetExceeded):
                await self.database.graphs.exhaust(scope)
            raise

    async def not_dispatched(self, request_id: str) -> None:
        try:
            # This clears a known-unsent replay barrier, not optional analytics.
            # Allow transient pool/row contention while keeping shutdown bounded.
            async with asyncio.timeout(UNSENT_CLEANUP_TIMEOUT_SECONDS):
                async with self.database.sessions.begin() as db:
                    row = await db.get(ProductInferenceRequest, request_id, with_for_update=True)
                    if row is None or row.status != "dispatching" or row.cost_usd is not None:
                        return
                    row.status, row.finished_at, row.next_attempt_at = "not_dispatched", now(), None
                    usage = await db.get(InferenceUsage, row.request_key)
                    if usage is not None:
                        usage.status, usage.finished_at = "not_dispatched", row.finished_at
                        usage.coverage_error = "not_dispatched"
        except Exception:  # noqa: BLE001 - preserve the original admission failure and unknown barrier
            log.warning("Native unsent inference cleanup was unavailable; the durable barrier remains.")

    async def _monitor(self, owner: asyncio.Task[Any], deadline: float | None = None) -> None:
        try:
            while True:
                await asyncio.sleep(1)
                await asyncio.to_thread(self._check_owner)
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise InferenceAdmissionError("The admitted graph inference deadline expired.")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - any lost ownership must cancel external work
            log.warning("Native inference ownership or its admitted deadline expired; cancelling local request.")
            owner.cancel()

    def _check_owner(self) -> None:
        self.store.database.check_owner()
        self.slots.check()

    async def observe(self, capture: UsageCapture) -> None:
        """Commit content-free usage and admission outcome together.

        Failure is allowed to retain the earlier durable unknown request; it
        must never turn a paid response into another inference retry.
        """
        admission = capture.admission
        assert admission is not None
        values = capture.values
        async with self.database.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, admission.id, with_for_update=True)
            usage = await db.get(InferenceUsage, values["id"], with_for_update=True)
            if row is None or usage is None:
                raise InferenceAdmissionError("The admitted inference accounting record is unavailable.")
            # Preserve response-reported IDs only. Allocated ID remains separately
            # available even when the gateway omits or replaces its header.
            row.gateway_id = capture.gateway_call_id or row.gateway_id
            stable = {"id", "request_key", "session_id", "turn_id", "actor_id", "model", "provider",
                      "provider_scope", "created_at", "receipt_key", "cost_usd", "cost_status", "cost_source"}
            for name, value in values.items():
                if name not in stable:
                    setattr(usage, name, value)
            if values.get("coverage_error") == "duplicate_provider_receipt":
                row.recovery_error, row.next_attempt_at = "duplicate_provider_receipt", None
            if (
                values.get("cost_source") == INCLUDED_COST_SOURCE
                and values.get("cost_usd") is None
                and values.get("status") == "completed"
            ):
                row.cost_usd = usage.cost_usd = None
                row.cost_source = usage.cost_source = INCLUDED_COST_SOURCE
                usage.cost_status = "missing"
                row.next_attempt_at = None
            cost = values.get("cost_usd")
            if row.cost_usd is None and cost is not None:
                receipt_key = row.gateway_receipt_key(row.gateway_id or row.id)
                duplicate = await db.scalar(select(ProductInferenceRequest.id).where(
                    ProductInferenceRequest.receipt_key == receipt_key,
                    ProductInferenceRequest.id != row.id,
                ))
                if duplicate:
                    usage.coverage_error = row.recovery_error = "duplicate_provider_receipt"
                    row.next_attempt_at = None
                else:
                    row.cost_usd = usage.cost_usd = cost
                    row.cost_source = usage.cost_source = values.get("cost_source")
                    row.receipt_key = usage.receipt_key = receipt_key
                    usage.cost_status = "actual"
                    row.next_attempt_at = None
            if capture.finished:
                row.status = (
                    "not_dispatched" if admission.unsent else
                    values["status"] if values["status"] in {"completed", "failed"} and (
                        capture.terminal or (capture.exhausted and not capture.streaming)
                    )
                    else "unknown"
                )
                row.finished_at = values["finished_at"]
                if admission.unsent:
                    row.next_attempt_at = None

    def proxy_request(self, request: httpx.Request, capture: UsageCapture) -> httpx.Request:
        from .product_inference_routes import broker_request

        self.validate_request(request, capture)
        return broker_request(self, request, capture)
