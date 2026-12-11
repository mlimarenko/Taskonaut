"""Product admission around native SDK HTTP requests, never a model loop.

The product's physical-request and cluster-slot limits are retained. A committed
dispatch is a replay barrier, including when its final acknowledgement was lost.
Only proven pre-connect failures may be retried by Temporal. Receipt recovery
never performs inference. No legacy run/model_requests rows are fabricated.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any, Literal, cast, get_args
from uuid import uuid4

import anyio
import httpx2 as httpx
from sqlalchemy import Integer, String, and_, func, select, text
from sqlalchemy.orm import Mapped, mapped_column

from .analytics import actual_cost
from .contracts import RunScope
from .inference_budget import MAX_OPERATING_COST_USD, InferenceBudget, StandingInferenceBudget
from .inference_routes import (
    SUBSCRIPTION_GATEWAY_SCOPE,
    DecisionBound,
    InferenceRoute,
    verified_decision_bound,
)
from .inference_usage import InferenceUsage
from .inference_wire import NonTextInputError, validate_decision_headers, validate_wire_user
from .models import Base, Session, Turn, User, now
from .product_inference_transport import BrokerUpstream

if TYPE_CHECKING:
    from app.config import Settings as ProductSettings

    from .database import Database
    from .inference_usage import UsageCapture

log = logging.getLogger(__name__)
UNSENT_CLEANUP_TIMEOUT_SECONDS = 10.0


InferenceDenialBasis = Literal[
    "standing_budget", "incomplete_coverage", "graph_model_steps", "prior_dispatch", "non_text_input", "other",
]
TRANSPORTED_DENIAL_BASES = frozenset(get_args(InferenceDenialBasis))


def transported_denial_basis(value: object) -> InferenceDenialBasis:
    """Coerce an untrusted broker header value to a finite local category."""
    if isinstance(value, str) and value in TRANSPORTED_DENIAL_BASES:
        return cast(InferenceDenialBasis, value)
    return "other"



class InferenceAdmissionError(RuntimeError):
    """Fixed, safe message; no request bodies, SQL values or credentials."""

    def __init__(self, message: str, *, basis: InferenceDenialBasis = "other") -> None:
        super().__init__(message)
        self.basis = basis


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


async def read_standing_budget(db: Any, budget: InferenceBudget) -> StandingInferenceBudget:
    """Read the same installation-wide ledger for admission and reporting."""
    from .product_billing import exact_sum

    statement = select(
        ProductInferenceRequest.cost_usd, ProductInferenceRequest.cost_source,
        ProductInferenceRequest.reserved_usd, InferenceUsage.id, ProductInferenceRequest.created_at,
    ).outerjoin(InferenceUsage, and_(
        InferenceUsage.id == ProductInferenceRequest.request_key,
        InferenceUsage.request_key == ProductInferenceRequest.request_key,
        InferenceUsage.session_id == ProductInferenceRequest.session_id,
        InferenceUsage.turn_id == ProductInferenceRequest.turn_id,
        InferenceUsage.actor_id == ProductInferenceRequest.actor_id,
        InferenceUsage.model == ProductInferenceRequest.model,
        InferenceUsage.provider_scope == ProductInferenceRequest.gateway_scope,
        InferenceUsage.provider_scope == SUBSCRIPTION_GATEWAY_SCOPE,
        InferenceUsage.provider == "openai_subscription",
    )).where(ProductInferenceRequest.status != "not_dispatched")
    rows = await db.execute(statement)
    settled: list[Decimal] = []
    reservations: list[Decimal] = []
    unknown = 0
    excluded = 0
    for cost, source, reserved, subscription_id, created_at in rows:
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
        if subscription_id is not None:
            excluded += 1
            continue
        actual = actual_cost(cost, "actual", source)
        hold = actual_cost(reserved, "actual", "reservation")
        if actual is not None:
            settled.append(actual)
        elif hold is not None and hold > 0:
            reservations.append(hold)
        else:
            unknown += 1
    settled_total = exact_sum(settled) or Decimal(0)
    held_total = exact_sum(reservations) or Decimal(0)
    committed = exact_sum((settled_total, held_total)) or Decimal(0)
    with localcontext() as context:
        context.prec = max(200, len(str(committed)) + len(str(budget.max_cost_usd)) + 10)
        remaining = max(Decimal(0), budget.max_cost_usd - committed)
    exhausted = committed >= budget.max_cost_usd
    quotes = [budget.reservation(tariff.alias) for tariff in budget.tariffs]
    fitting = any(quote is not None and quote <= remaining for quote in quotes)
    reason = ("incomplete_coverage" if unknown else "exhausted" if exhausted
              else "no_fitting_reservation" if not fitting else None)
    return StandingInferenceBudget(
        cost_basis="metered_api", excluded_subscription_requests=excluded,
        ceiling_usd=budget.max_cost_usd, settled_usd=settled_total,
        open_reservations_usd=held_total, committed_usd=committed,
        remaining_usd=None if unknown else remaining, coverage="incomplete" if unknown else "complete",
        unknown_dispatched_count=unknown, budget_digest=budget.digest, since=budget.since,
        exhausted=exhausted, admission_blocked=reason is not None, block_reason=reason,
    )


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

    async def close(self) -> None:
        if self.released:
            return
        self.released = True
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

    def decision_bound(self, route: InferenceRoute) -> DecisionBound:
        settings = self.database.settings
        budget = settings.inference_budget
        if budget is None or settings.inference_acceptance is not None:
            raise InferenceAdmissionError("Decisions requires a standing budget without a Responses-only qualification.")
        if budget.max_cost_usd > MAX_OPERATING_COST_USD:
            raise InferenceAdmissionError("The standing budget exceeds the Decisions cost ceiling.")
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
            if bound.max_output_tokens > budget.output_limit:
                raise InferenceAdmissionError("The Decisions route exceeds the admitted output ceiling.")
        else:
            # A free-output provider can only reserve its documented input side.
            # A non-zero output tariff would leave real spend unbounded.
            if tariff.output_usd_per_million != 0:
                raise InferenceAdmissionError("An input-only Decisions route requires a free output tariff.")
            if bound.max_input_tokens is None or bound.max_input_tokens > budget.max_input_tokens:
                raise InferenceAdmissionError("The Decisions input bound exceeds the admitted input ceiling.")
        return bound

    async def start(self, *, recovery: bool = True) -> None:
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
        if recovery:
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
            raise InferenceAdmissionError("Product inference admission is not running.")
        return self.upstream.client(self.database.settings.model_timeout_seconds)

    async def verify_gateway_model(self, scope: RunScope, *, alias: str | None = None) -> None:
        from pydantic import SecretStr

        from .gateway_catalog import GatewayCatalogError, fetch_gateway_models

        route = self.model_route(scope, alias=alias)
        try:
            models = await fetch_gateway_models(
                self.settings.litellm_api_base, SecretStr(self.settings.litellm_api_key),
            )
        except GatewayCatalogError:
            raise InferenceAdmissionError("The gateway model availability could not be verified.") from None
        if route.model not in models:
            raise InferenceAdmissionError("The model is no longer available to the gateway key.")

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
        base = self.settings.litellm_api_base.rstrip("/")
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity",
                   "Authorization": "Bearer " + self.settings.litellm_api_key}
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
            raise InferenceAdmissionError("Product inference admission is not running.")
        if not self.remote and self.slots.capacity != self.settings.max_concurrent_model_requests:
            raise InferenceAdmissionError("Model capacity policy changed; restart this broker before admitting work.")
        fallback, scope = capture.activity.fallback, capture.activity.scope
        selected_route = self.model_route(scope, alias=fallback.model) if fallback else self.model_route(scope)
        protocol = selected_route.protocol
        if request.extensions.get("taskonaut_route", selected_route).authority_identity != selected_route.authority_identity:
            raise InferenceAdmissionError("The model/account route changed before admission.")
        base = self.settings.litellm_api_base.rstrip("/")
        expected = httpx.URL(base + "/")
        target = request.url
        operations = (
            ("decisions",) if protocol == "decisions"
            else ("responses", "responses/compact", "chat/completions")
        )
        routes = {expected.path + part for part in operations}
        if fallback is not None and (
            self.remote or policy is not None or scope.graph is None
            or protocol != "responses" or target.path != expected.path + "responses"
        ):
            raise InferenceAdmissionError("The fallback does not bind an eligible agent request.")
        if (
            (target.scheme, target.host, target.port) != (expected.scheme, expected.host, expected.port)
            or target.path not in routes or target.query
            or (not self.remote and (
                not self.settings.litellm_api_key
                or not hmac.compare_digest(
                    request.headers.get("authorization", ""),
                    "Bearer " + self.settings.litellm_api_key,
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
        elif budget is not None:
            try:
                budget.validate_wire(selected_route.alias, body)
            except NonTextInputError:
                raise InferenceAdmissionError("Only text model input is permitted.", basis="non_text_input") from None
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError(
                    "The native request does not meet the standing inference budget."
                ) from None
        if policy := self.database.settings.inference_acceptance:
            try:
                if protocol != "responses" or target.path != expected.path + "responses":
                    raise ValueError("Acceptance requires its selected Responses route.")
                policy.validate_wire(selected_route.alias, body, len(request.content), capture.values["created_at"])
            except NonTextInputError:
                raise InferenceAdmissionError("Only text model input is permitted.", basis="non_text_input") from None
            except (ValueError, TypeError, RecursionError):
                raise InferenceAdmissionError("The native request does not meet the active acceptance limits.") from None
        return self.scope()

    async def admit(self, request: httpx.Request, capture: UsageCapture) -> Admission:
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
            logical_identity = f"{logical_identity}/fallback/{activity.requests}"
            logical_key = hashlib.sha256(f"{logical_identity}/{activity.requests}".encode()).hexdigest()
        request_id = str(uuid4())  # Allocated before any cancellable admission I/O.
        graph_remaining: float | None = None
        permit = await self.slots.acquire()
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
                    raise InferenceAdmissionError("Inference authority changed before dispatch.")
                try:
                    selected_route.authorize(actor.role)
                except PermissionError:
                    raise InferenceAdmissionError("The model/account is not permitted for this role.") from None
                if (
                    session.deleted or session.status != "running"
                    or session.active_turn != turn.id or turn.status != "running"
                    or turn.actor_id != scope.actor_id or turn.session_id != scope.session_id
                    or not actor.enabled
                    or (session.visibility == "private" and session.owner_id != actor.id)
                ):
                    raise InferenceAdmissionError("Inference authority changed before dispatch.")
                grants = await self.database.scope_grants(db, scope, session)
                if [(g.id, g.revision) for g in grants] != [(g.id, g.revision) for g in scope.grants]:
                    raise InferenceAdmissionError("Connection access changed before inference dispatch.")
                from .agent_graph_models import AgentGraphAdmission
                graph_admission = await db.get(AgentGraphAdmission, scope.turn_id)
                if fallback is not None:
                    rejected = await db.scalar(select(ProductInferenceRequest.id).where(
                        ProductInferenceRequest.request_key == fallback.rejected_request_key,
                        ProductInferenceRequest.logical_key == primary_key,
                        ProductInferenceRequest.status == "failed",
                        ProductInferenceRequest.finished_at.is_not(None),
                        ProductInferenceRequest.model == scope.model,
                        ProductInferenceRequest.turn_id == scope.turn_id,
                        ProductInferenceRequest.session_id == scope.session_id,
                        ProductInferenceRequest.actor_id == scope.actor_id,
                        ProductInferenceRequest.gateway_scope == gateway,
                        ProductInferenceRequest.key_hash == key_hash,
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
                            responses=protocol == "responses" and request.url.path.endswith("/responses"),
                        )
                        node = await self.database.graphs.authorize(db, scope)
                        graph_remaining = await self.database.graphs.remaining_seconds(db, scope, node)
                    except GraphBudgetExceeded as error:
                        raise InferenceAdmissionError(
                            "Product graph admission refused; no new model request was dispatched.",
                            basis="graph_model_steps" if error.resource == "model_steps" else "other",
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
                if budget is None:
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
                # The standing budget serializes every route on one ledger lock.
                # Settled cost wins; an unsettled dispatch keeps its full
                # worst-case reservation, so failed or unpriced requests are not
                # refunded and cannot silently reset the allowance.
                if budget is not None:
                    if reservation is None:
                        raise InferenceAdmissionError("This model route has no admitted tariff.")
                    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"), {
                        "scope": "taskonaut-inference-budget/" + budget.digest,
                    })
                    standing = await read_standing_budget(db, budget)
                    if standing.coverage == "incomplete":
                        raise InferenceAdmissionError(
                            "The standing inference budget has incomplete coverage.",
                            basis="incomplete_coverage",
                        )
                    if standing.remaining_usd is None or reservation > standing.remaining_usd:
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
                capture.values["provider_scope"] = gateway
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
            # These server-owned headers carry only the allocated request ID.
            if capture.values["provider"] == "litellm":
                request.headers["x-litellm-call-id"] = request_id
                request.headers["x-litellm-spend-logs-metadata"] = json.dumps({"taskonaut_request_id": request_id})
            capture.admission = admission
            current = asyncio.current_task()
            assert current is not None
            self.active.add(current)
            admission.owner = current
            current.add_done_callback(self.active.discard)
            admission.monitor = asyncio.create_task(self._monitor(current, graph_remaining))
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

    async def _monitor(self, owner: asyncio.Task[Any], remaining: float | None = None) -> None:
        deadline = asyncio.get_running_loop().time() + remaining if remaining is not None else None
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
            cost = values.get("cost_usd")
            if row.cost_usd is None and cost is not None:
                receipt_key = hashlib.sha256(
                    f"{row.gateway_scope}/{row.key_hash}/{row.gateway_id or row.id}".encode()
                ).hexdigest()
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

    async def recover_once(self) -> int:
        if self.recovery is None:
            raise InferenceAdmissionError("Product inference recovery is not running.")
        return await self.recovery.poll()

    def proxy_request(self, request: httpx.Request, capture: UsageCapture) -> httpx.Request:
        from .product_inference_routes import broker_request

        self.validate_request(request, capture)
        return broker_request(self, request, capture)
