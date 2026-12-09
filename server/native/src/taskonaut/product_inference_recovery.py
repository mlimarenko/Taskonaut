"""Exact cost-receipt lookup for admitted native requests; no inference replay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import IntegrityError

from .inference_usage import InferenceUsage, money
from .models import Event, Turn, now
from .product_inference import ProductInferenceRequest

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .product_inference import ProductInferenceService

log = logging.getLogger(__name__)


def read_failure_evidence(path: str, expected_sha256: str) -> dict:
    from app.spend_recovery import MAX_RECEIPT_BYTES, ReceiptError

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ReceiptError("invalid_operator_evidence")
        data = source.read(MAX_RECEIPT_BYTES + 1)
    if len(data) > MAX_RECEIPT_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ReceiptError("invalid_operator_evidence")
    evidence = json.loads(data)
    if not isinstance(evidence, dict):
        raise ReceiptError("invalid_operator_evidence")
    return evidence


class ProductInferenceRecovery:
    def __init__(self, service: ProductInferenceService):
        self.service = service
        self.task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.watch())

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def carried_ids(self, db) -> frozenset[str]:
        from .financial_carry import carried_request_ids, carry_pin_from_state, protected_financial_state

        # The protected installation state decides whether a carry exists. A
        # missing or foreign carry receipt must stop recovery, never turn the
        # historical subset into native work.
        state = protected_financial_state(self.service.database.settings)
        return await carried_request_ids(db, pin=carry_pin_from_state(state))

    def matches(self, row: ProductInferenceRequest) -> bool:
        from .inference_routes import SUBSCRIPTION_GATEWAY_SCOPE

        # A withdrawn model can still owe a receipt for a request it already served.
        # Recovery is bound to the original gateway and key, not today's model grants.
        return bool(
            self.service.settings.litellm_spend_recovery_enabled
            and row.key_hash and row.gateway_scope and row.gateway_scope != SUBSCRIPTION_GATEWAY_SCOPE
            and (row.gateway_scope, row.key_hash) == self.service.scope()
        )

    async def _incomplete_tool_call(self, db: AsyncSession, turn: Turn) -> bool:
        from .failure_diagnostics import FAILURE_KIND, safe_failure_metadata

        sealed = await db.scalar(select(Event.content).where(
            Event.session_id == turn.session_id, Event.turn_id == turn.id,
            Event.kind == FAILURE_KIND, Event.identity == f"failure-diagnostics:{turn.id}",
        ))
        if sealed is None:
            return False
        try:
            metadata = safe_failure_metadata(json.loads(self.service.database.security.unseal(sealed)))
        except (InvalidToken, ValueError):
            return False
        if metadata is None:
            return False
        terminal = metadata["exception_chain"][-1]
        return terminal.get("application_type", terminal["type"]) == "IncompleteToolCall"

    async def _response_case(
        self, db: AsyncSession, row: ProductInferenceRequest | None, usage: InferenceUsage | None, turn: Turn | None,
    ) -> str | None:
        if not (
            row is not None and row.status == "unknown" and row.finished_at and self.matches(row)
            and turn is not None and turn.id == row.turn_id
            and usage is not None and usage.finished_at == row.finished_at
            and usage.provider == "litellm" and usage.provider_request_id
            and usage.provider_request_id == row.gateway_id
            and usage.response_id is None
            and (usage.session_id, usage.turn_id, usage.actor_id, usage.model)
            == (row.session_id, row.turn_id, row.actor_id, row.model)
        ):
            return None
        if (
            turn.status == "stopped" and usage.status == "interrupted"
            and usage.coverage_error == "invalid_usage_frame"
            and usage.provider_scope == row.gateway_scope and usage.request_key == row.request_key
            and usage.cost_status == "missing"
            and all(value is None for value in (row.cost_usd, usage.cost_usd, row.cost_source,
                                                usage.cost_source, row.cost_receipt_id,
                                                row.receipt_key, usage.receipt_key))
        ):
            return "stopped_invalid_frame"
        if usage.coverage_error is not None:
            return None
        if turn.status == "failed" and usage.status == "failed":
            return "gateway_rejection"
        cost = money(row.cost_usd)
        if usage.status != "interrupted" or cost is None or Decimal(cost) <= 0 or money(usage.cost_usd) != cost:
            return None
        if turn.status == "completed":
            return "interrupted_stream"
        reservation = money(row.reserved_usd)
        if (
            turn.status == "failed" and turn.finished_at and turn.result is None and turn.result_accepted is not True
            and (turn.session_id, turn.actor_id) == (row.session_id, row.actor_id)
            and reservation is not None and Decimal(cost) <= Decimal(reservation)
            and usage.operation == "inference" and usage.cost_status == "actual"
            and row.cost_source == usage.cost_source == "response_usage" and row.recovery_error is None
            and usage.provider_scope == row.gateway_scope and usage.request_key == row.request_key
            and row.receipt_key and usage.receipt_key == row.receipt_key
            and await self._incomplete_tool_call(db, turn)
        ):
            return "failed_incomplete_tool_call"
        return None

    async def reconcile_failed_response(self, request_id: str, evidence: dict, evidence_sha256: str) -> bool:
        """Settle a local response failure using an operator-verified terminal receipt.

        The installer operator supplies a hash-pinned, independently checked
        read-only gateway projection. This is not an application-key receipt
        API, a delivered response, or a statement that an unpriced request was free.
        """
        from app.spend_recovery import ReceiptError, receipt_identity

        fields = {"format", "source", "gateway_scope", "gateway_pod_uid", "collected_at", "record"}
        if (
            set(evidence) != fields or type(evidence.get("format")) is not int or evidence["format"] != 1
            or evidence.get("source") != "litellm_database_readonly"
            or not isinstance(evidence.get("gateway_pod_uid"), str) or not evidence["gateway_pod_uid"]
        ):
            raise ReceiptError("invalid_operator_evidence")
        if (
            str(UUID(evidence["gateway_pod_uid"])) != evidence["gateway_pod_uid"]
            or len(evidence_sha256) != 64 or any(char not in "0123456789abcdef" for char in evidence_sha256)
        ):
            raise ReceiptError("invalid_operator_evidence")
        async with self.service.database.sessions() as db:
            if request_id in await self.carried_ids(db):
                return False
            row = await db.get(ProductInferenceRequest, request_id)
            if row is None:
                return False
            usage = await db.get(InferenceUsage, row.request_key)
            turn = await db.get(Turn, row.turn_id)
            case = await self._response_case(db, row, usage, turn)
            if row is None or usage is None or case is None:
                return False
        if evidence["gateway_scope"] != row.gateway_scope:
            raise ReceiptError("scope_mismatch")
        raw_record = evidence["record"]
        if not isinstance(raw_record, dict) or set(raw_record) - {
            "request_id", "api_key", "litellm_call_id", "metadata", "status", "endTime", "spend",
        }:
            raise ReceiptError("invalid_operator_evidence")
        record = receipt_identity(raw_record, {
            "id": row.id, "gateway_id": row.gateway_id or "", "key_hash": row.key_hash,
        })
        error = record["metadata"].get("error_information")
        recovered_cost = None
        if case == "gateway_rejection":
            if (
                record.get("status") != "failure" or not isinstance(error, dict)
                or error.get("error_class") != "BadRequestError" or error.get("error_code") != "400"
            ):
                return False
            evidence_kind = "operator_verified_gateway_bad_request_400"
        else:
            cost = money(record.get("spend"))
            if record.get("status") != "success" or error not in (None, {}) or cost is None:
                return False
            if case == "stopped_invalid_frame":
                reservation = money(row.reserved_usd)
                if reservation is None or not 0 < Decimal(cost) <= Decimal(reservation):
                    return False
                recovered_cost = cost
                evidence_kind = "operator_verified_gateway_terminal_invalid_usage_frame"
            else:
                if cost != money(row.cost_usd) or cost != money(usage.cost_usd):
                    return False
                evidence_kind = (
                    "operator_verified_gateway_terminal_incomplete_tool_call" if case == "failed_incomplete_tool_call"
                    else "operator_verified_gateway_terminal_interrupted_stream"
                )
        try:
            ended = datetime.fromisoformat(record.get("endTime", ""))
            collected = datetime.fromisoformat(evidence["collected_at"])
        except (TypeError, ValueError):
            raise ReceiptError("invalid_operator_evidence") from None
        if (
            ended.tzinfo is None or collected.tzinfo is None
            or not datetime.fromisoformat(row.created_at) <= ended <= collected <= datetime.now(UTC)
        ):
            raise ReceiptError("invalid_operator_evidence")
        def binding(current: ProductInferenceRequest) -> tuple:
            return (
                current.gateway_scope, current.key_hash, current.gateway_id, current.request_key,
                current.session_id, current.turn_id, current.actor_id, current.model,
                current.created_at, current.finished_at, current.cost_usd, current.reserved_usd,
                current.cost_source, current.cost_receipt_id, current.receipt_key,
            )

        original_scope = binding(row)
        async with self.service.database.sessions.begin() as db:
            if request_id in await self.carried_ids(db):
                return False
            turn = await db.get(Turn, row.turn_id, with_for_update=True)
            row = await db.get(ProductInferenceRequest, request_id, with_for_update=True)
            usage = await db.get(InferenceUsage, row.request_key, with_for_update=True) if row else None
            if row is None or usage is None or await self._response_case(db, row, usage, turn) != case:
                return False
            if binding(row) != original_scope:
                return False
            row.status = "failed"
            if case != "gateway_rejection":
                # The response was not delivered; only the gateway's terminal
                # charge is known. Neither this result nor inference is replayed.
                usage.status = "failed"
            if recovered_cost is not None:
                self._record_charge(row, usage, record["request_id"], recovered_cost)
            db.add(Event(
                session_id=row.session_id, turn_id=row.turn_id,
                kind="inference_response_failure_reconciled",
                identity=f"inference-response-failure:{row.id}",
                content=json.dumps({
                    "request_id": row.id, "provider_request_id": usage.provider_request_id,
                    "previous_status": "unknown", "status": "failed",
                    "cost": "recovered" if recovered_cost is not None else "unchanged",
                    "evidence": evidence_kind,
                    "gateway_status": record["status"],
                    "response_delivery": "rejected" if case == "gateway_rejection" else "interrupted",
                    "evidence_sha256": evidence_sha256,
                    "gateway_pod_uid": evidence["gateway_pod_uid"],
                    "gateway_receipt_id": record["request_id"],
                }),
            ))
            return True

    async def _orphan(self, row: ProductInferenceRequest) -> None:
        if row.status != "dispatching":
            return
        async with self.service.database.sessions.begin() as db:
            if row.id in await self.carried_ids(db):
                return
            live = await db.scalar(text(
                "SELECT 1 FROM pg_stat_activity WHERE pid=:pid AND backend_start=CAST(:started AS timestamptz)"
            ), {"pid": row.owner_pid, "started": datetime.fromisoformat(row.owner_started)})
            if live:
                return
            current = await db.get(ProductInferenceRequest, row.id, with_for_update=True)
            if current is not None and current.status == "dispatching":
                current.status = "unknown"
                current.finished_at = now()
                usage = await db.get(InferenceUsage, current.request_key)
                if usage is not None and usage.status == "pending":
                    usage.status, usage.finished_at = "interrupted", current.finished_at
                    usage.coverage_error = "request_owner_lost"

    async def finalize_stale_dispatch(self) -> int:
        """Finalize a dispatch whose local call outlived the bounded model timeout.

        A live owner backend proves the process still exists, not that its
        response stream will ever end. The model timeout bounds the provider
        call; a dispatch older than that bound plus a settlement margin is an
        interrupted attempt, never a reason to keep a turn running forever.
        The cost receipt stays recoverable; only the local dispatch state ends.
        """
        from app.spend_recovery import BATCH_SIZE

        timeout = int(getattr(
            self.service.database.settings, "model_timeout_seconds", 300,
        ))
        cutoff = (datetime.now(UTC) - timedelta(seconds=timeout + 60)).isoformat()
        async with self.service.database.sessions.begin() as db:
            carried = await self.carried_ids(db)
            rows = list((await db.scalars(select(ProductInferenceRequest).where(
                ProductInferenceRequest.id.not_in(carried),
                ProductInferenceRequest.status == "dispatching",
                ProductInferenceRequest.created_at <= cutoff,
            ).order_by(ProductInferenceRequest.created_at, ProductInferenceRequest.id).limit(BATCH_SIZE))).all())
            for row in rows:
                current = await db.get(ProductInferenceRequest, row.id, with_for_update=True)
                if current is None or current.status != "dispatching":
                    continue
                current.status = "unknown"
                current.finished_at = now()
                current.recovery_error = "dispatch_timeout"
                current.next_attempt_at = now()
                usage = await db.get(InferenceUsage, current.request_key)
                if usage is not None and usage.status == "pending":
                    usage.status = "interrupted"
                    usage.finished_at = current.finished_at
                    usage.coverage_error = "dispatch_timeout"
        return len(rows)

    async def recover_orphans(self) -> int:
        """No TTL reclaim: exact owner backend absence proves local work died."""
        from app.spend_recovery import BATCH_SIZE

        async with self.service.database.sessions() as db:
            carried = await self.carried_ids(db)
            identifiers = (await db.execute(text("""
                SELECT r.id FROM taskonaut_product_inference_requests r
                WHERE r.status='dispatching' AND r.id != ALL(CAST(:carried AS text[])) AND NOT EXISTS (
                    SELECT 1 FROM pg_stat_activity a
                    WHERE a.pid=r.owner_pid AND a.backend_start=CAST(r.owner_started AS timestamptz)
                ) ORDER BY r.created_at,r.id LIMIT :limit
            """), {"limit": BATCH_SIZE, "carried": sorted(carried)})).scalars().all()
            rows = list((await db.scalars(select(ProductInferenceRequest).where(
                ProductInferenceRequest.id.in_(identifiers),
            ))).all()) if identifiers else []
        for row in rows:
            await self._orphan(row)  # Recheck in a fresh transaction/snapshot.
        return len(rows)

    async def defer(self, row: ProductInferenceRequest, reason: str) -> None:
        async with self.service.database.sessions.begin() as db:
            if row.id in await self.carried_ids(db):
                return
            current = await db.get(ProductInferenceRequest, row.id, with_for_update=True)
            if current is None or current.cost_usd is not None or not self.matches(current):
                return
            current.recovery_attempts += 1
            current.recovery_error = reason
            # Permissions can be repaired without changing the request's key
            # scope. Keep a bounded retry instead of permanently abandoning
            # a paid request after the first 401/403.
            retryable = reason in {"not_found", "gateway_unavailable", "receipt_access_denied"}
            current.next_attempt_at = (
                datetime.now(UTC) + timedelta(seconds=min(3600, 60 * 2 ** min(current.recovery_attempts - 1, 6)))
            ).isoformat() if retryable else None

    @staticmethod
    def _record_charge(
        row: ProductInferenceRequest, usage: InferenceUsage, receipt_id: str, cost: str,
    ) -> None:
        key = hashlib.sha256(f"{row.gateway_scope}/{row.key_hash}/{receipt_id}".encode()).hexdigest()
        row.receipt_key = usage.receipt_key = key
        row.cost_usd = usage.cost_usd = cost
        row.cost_source = usage.cost_source = "gateway_recovery"
        # Keep long Responses IDs addressable within the existing column width.
        row.cost_receipt_id = (
            receipt_id if len(receipt_id) <= 200
            else "sha256:" + hashlib.sha256(receipt_id.encode()).hexdigest()
        )
        row.recovery_error, row.next_attempt_at = None, None
        usage.cost_status = "actual"

    async def settle(self, row: ProductInferenceRequest, receipt_id: str, cost: str) -> bool:
        if money(cost) is None:
            return False
        async with self.service.database.sessions.begin() as db:
            if row.id in await self.carried_ids(db):
                return False
            current = await db.get(ProductInferenceRequest, row.id, with_for_update=True)
            if (
                current is None or current.cost_usd is not None or not self.matches(current)
                or (current.gateway_scope, current.key_hash) != (row.gateway_scope, row.key_hash)
                or current.status == "not_dispatched"
            ):
                return False
            usage = await db.get(InferenceUsage, current.request_key, with_for_update=True)
            if usage is None:
                return False
            self._record_charge(current, usage, receipt_id, cost)
            if current.status == "dispatching":
                # A spend receipt proves the charge, not delivery of the SDK
                # response. Never claim that missing response acknowledgement.
                current.status, current.finished_at = "unknown", now()
                usage.status, usage.finished_at = "interrupted", current.finished_at
                usage.coverage_error = usage.coverage_error or "response_outcome_unknown"
            return True

    async def _lookup(self, client: httpx.AsyncClient, row: ProductInferenceRequest) -> object:
        from app.spend_recovery import MAX_RECEIPT_BYTES, REQUEST_TIMEOUT, ReceiptError

        settings = self.service.settings
        base, key = settings.litellm_api_base.rstrip("/").removesuffix("/v1"), settings.litellm_api_key
        created = datetime.fromisoformat(row.created_at)
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with client.stream(
                "GET", base + "/spend/logs/v2",
                params={
                    "request_id": row.id, "api_key": row.key_hash,
                    "start_date": (created.astimezone(UTC) - timedelta(days=1)).strftime("%Y-%m-%d 00:00:00"),
                    "end_date": (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00"),
                    "page": 1, "page_size": 2,
                },
                headers={"Authorization": "Bearer " + key}, follow_redirects=False,
            ) as response:
                if response.status_code in {401, 403}:
                    raise ReceiptError("receipt_access_denied")
                if response.status_code != 200:
                    raise ReceiptError("gateway_unavailable")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > MAX_RECEIPT_BYTES:
                        raise ReceiptError("oversized_receipt")
                    data.extend(chunk)
        if not self.matches(row) or self.service.settings.litellm_api_key != key:
            raise ReceiptError("scope_mismatch")
        return json.loads(data, parse_float=Decimal)

    async def process(self, client: httpx.AsyncClient, row: ProductInferenceRequest) -> None:
        from app.spend_recovery import ReceiptError, receipt

        if row.cost_usd is not None or row.status == "not_dispatched" or not self.matches(row):
            return
        async with self.service.database.sessions() as db:
            if row.id in await self.carried_ids(db):
                return
        try:
            identifier, cost = receipt(await self._lookup(client, row), {
                "id": row.id, "gateway_id": row.gateway_id or "", "key_hash": row.key_hash,
            })
            if money(cost) is None:
                raise ReceiptError("invalid_receipt")
            # Reuse the exact legacy receipt validator, including rejection of
            # unverified log zero and ambiguous/conflicting request identifiers.
            await self.settle(row, identifier, cost)
        except asyncio.CancelledError:
            raise
        except ReceiptError as error:
            await self.defer(row, str(error))
        except IntegrityError:
            await self.defer(row, "receipt_already_used")
        except (httpx.HTTPError, TimeoutError):
            await self.defer(row, "gateway_unavailable")
        except (ValueError, TypeError, RecursionError):
            await self.defer(row, "invalid_receipt")

    async def poll(self, client: httpx.AsyncClient | None = None) -> int:
        from app.spend_recovery import BATCH_SIZE, REQUEST_TIMEOUT

        from .financial_carry import protected_financial_state

        # A committed resume is not enough: activation may still need to
        # replay the carry check before it records completion in this file.
        if protected_financial_state(self.service.database.settings).get("activation_pending"):
            return 0
        orphaned = await self.recover_orphans()
        stale = await self.finalize_stale_dispatch()
        if not self.service.settings.litellm_spend_recovery_enabled:
            return orphaned + stale
        gateway, key_hash = self.service.scope()
        async with self.service.database.sessions() as db:
            carried = await self.carried_ids(db)
            rows = list((await db.scalars(select(ProductInferenceRequest).where(
                ProductInferenceRequest.id.not_in(carried),
                ProductInferenceRequest.cost_usd.is_(None),
                ProductInferenceRequest.status != "not_dispatched",
                ProductInferenceRequest.gateway_scope == gateway,
                ProductInferenceRequest.key_hash == key_hash,
                or_(
                    ProductInferenceRequest.next_attempt_at <= now(),
                    # Earlier versions parked access-denied receipts forever.
                    # Re-admit only that repairable state; ambiguous or invalid
                    # charge evidence still requires explicit investigation.
                    and_(
                        ProductInferenceRequest.next_attempt_at.is_(None),
                        ProductInferenceRequest.recovery_error == "receipt_access_denied",
                    ),
                ),
            ).order_by(ProductInferenceRequest.next_attempt_at, ProductInferenceRequest.id).limit(BATCH_SIZE))).all())
        if client is None:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, limits=httpx.Limits(max_connections=1)) as owned:
                for row in rows:
                    await self.process(owned, row)
        else:
            for row in rows:
                await self.process(client, row)
        return orphaned + stale + len(rows)

    async def watch(self) -> None:
        from app.spend_recovery import POLL_SECONDS

        while True:
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - failed lookup must never replay inference
                # Provider/DB errors may include secrets; log no exception body.
                log.warning("Native cost receipt recovery paused; admitted requests remain recorded.")
            await asyncio.sleep(POLL_SECONDS)
