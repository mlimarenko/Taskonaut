"""Recovery must settle only exact independently evidenced response failures."""

import copy
import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.spend_recovery import ReceiptError
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import ComputerOperation, Effect, Event, Turn
from taskonaut.product_drain import ProductDrainError, ProductDrainService
from taskonaut.product_drain_models import ProductDrainReceipt, ProductDrainState, ProductDrainWorker
from taskonaut.product_inference import (
    ProductInferenceRequest,
    ProductInferenceService,
    included_attempt,
    included_gateway_scope,
    read_standing_budget,
)
from taskonaut.product_inference_recovery import ProductInferenceRecovery, read_failure_evidence
from taskonaut.security import Security


class RecoveryStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_standalone_starts_recovery_during_inference_startup(self):
        for role in ("standalone", "broker", "worker"):
            with self.subTest(role=role):
                settings = SimpleNamespace(
                    taskonaut_runtime_role=role, taskonaut_separate_broker=role != "standalone",
                    max_concurrent_model_requests=1,
                )
                db = SimpleNamespace(settings=SimpleNamespace(postgres_url="configured"), product_identity=object())
                inference = ProductInferenceService(db, settings, SimpleNamespace(database=object()))
                with (
                    patch("app.model_slots.PostgresModelSlots") as slots,
                    patch.object(ProductInferenceRecovery, "start") as start,
                ):
                    slots.return_value.capacity = 1
                    self.addAsyncCleanup(inference.close)
                    await inference.start()
                    if role == "standalone":
                        start.assert_called_once()
                    else:
                        start.assert_not_called()
                    self.assertEqual(inference.recovery is not None, role != "worker")


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            for table in (Turn.__table__, ProductInferenceRequest.__table__, InferenceUsage.__table__,
                          Event.__table__, Effect.__table__, ComputerOperation.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        database = SimpleNamespace(
            sessions=self.sessions, security=Security(Fernet.generate_key()),
            settings=SimpleNamespace(product_mode="existing", installation_root=Path("/fixture")),
        )
        self.enterContext(patch("taskonaut.financial_carry.read_state", return_value={"activation_pending": False}))
        self.recovery = ProductInferenceRecovery(SimpleNamespace(
            database=database, settings=SimpleNamespace(
                litellm_spend_recovery_enabled=True,
                litellm_spend_recovery_base="http://litellm-admin.llm.svc:9444",
                litellm_api_base="https://generation.example.test/v1",
                litellm_api_key="test-key",
            ),
            scope=lambda: ("scope", "key")))
        self.recovery.carried_ids = AsyncMock(return_value=frozenset())
        self.evidence = {
            "format": 1, "source": "litellm_database_readonly", "gateway_scope": "scope",
            "gateway_pod_uid": "00000000-0000-4000-8000-000000000001",
            "collected_at": "2026-10-30T12:00:10+00:00",
            "record": {"request_id": "request", "api_key": "key", "litellm_call_id": "gateway",
                       "metadata": {"taskonaut_request_id": "request"}, "status": "success",
                       "endTime": "2026-10-30T12:00:05+00:00", "spend": "0.25"},
        }
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn-key",
                        request_fingerprint="f", prompt="fixture", model="test", status="completed",
                        workflow_id="workflow"))
            db.add(ProductInferenceRequest(id="request", request_key="usage", logical_key="logical",
                   session_id="session", turn_id="turn", actor_id="actor", authority_version="a", model="test",
                   gateway_scope="scope", key_hash="key", status="unknown", gateway_id="gateway",
                   created_at="2026-10-30T12:00:00+00:00", finished_at="2026-10-30T12:00:04+00:00",
                   cost_usd="0.25", cost_source="receipt", owner_pid=1, owner_started="2026-10-30T12:00:00+00:00"))
            db.add(InferenceUsage(id="usage", request_key="usage", session_id="session", turn_id="turn",
                   actor_id="actor", model="test", provider="litellm", provider_scope="scope",
                   provider_request_id="gateway", created_at="2026-10-30T12:00:00+00:00",
                   finished_at="2026-10-30T12:00:04+00:00", cost_usd="0.25", cost_status="actual",
                   status="interrupted"))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def included_evidence(self):
        key_hash = "1" * 64
        scope = included_gateway_scope(key_hash)
        self.recovery.service.database.settings.policy_route = lambda alias: SimpleNamespace(included_only=True)
        self.recovery.service.route_scope = lambda route: (scope, key_hash)
        async with self.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            turn = await db.get(Turn, "turn")
            turn.status, turn.finished_at = "failed", "2026-10-30T12:00:06+00:00"
            row.status = usage.status = "completed"
            row.gateway_scope = usage.provider_scope = scope
            row.key_hash = key_hash
            row.gateway_id = usage.provider_request_id = row.id
            row.cost_source = usage.cost_source = row.cost_usd = usage.cost_usd = None
            usage.provider, usage.operation, usage.response_model = "litellm_included", "inference", row.model
            usage.cost_status = "missing"
            usage.provider_timestamp = "2026-10-30T12:00:02+00:00"
            usage.input_tokens, usage.output_tokens, usage.total_tokens = 13, 2, 15
        evidence = copy.deepcopy(self.evidence)
        evidence["gateway_scope"] = scope
        evidence["included_route"] = {"billing": "included-only", "model_id": "sub", "single_dispatch": True}
        evidence["record"].update(
            request_id="provider-response", litellm_call_id="request", api_key=key_hash,
            model_id="sub", model_group="test", prompt_tokens=13, completion_tokens=2, total_tokens=15,
            startTime="2026-10-30T12:00:01+00:00", endTime="2026-10-30T12:00:03+00:00", spend="0",
        )
        return evidence

    async def test_included_reconciliation_binds_receipt_once_without_claiming_a_price_or_delivery(self):
        evidence = await self.included_evidence()
        self.assertTrue(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            self.assertTrue(included_attempt(vars(row), vars(usage)))
            self.assertEqual(row.cost_receipt_id, "provider-response")
            self.assertTrue(row.receipt_key and row.receipt_key == usage.receipt_key)
            self.assertEqual((row.cost_usd, usage.cost_usd, usage.cost_status), (None, None, "missing"))
            self.assertEqual((await db.get(Turn, "turn")).status, "failed")
            event = (await db.scalars(select(Event))).one()
            self.assertEqual(event.kind, "inference_included_route_reconciled")
            self.assertEqual(json.loads(event.content)["evidence_sha256"], "d" * 64)

    async def disconnect_evidence(self):
        evidence = await self.included_evidence()
        async with self.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            row.status, usage.status = "unknown", "interrupted"
            usage.input_tokens = usage.output_tokens = usage.total_tokens = None
        evidence["record"].update(
            endTime="2026-10-30T12:00:08+00:00",
            metadata={"litellm_call_id": "request", "spend_logs_metadata": {"taskonaut_request_id": "request"},
                      "attempted_retries": 0, "usage_object": {"prompt_tokens": 13, "completion_tokens": 2, "total_tokens": 15},
                      "error_information": {"error_class": "ClientDisconnected", "error_code": "499"}},
        )
        return evidence

    async def overload_evidence(self):
        evidence = await self.disconnect_evidence()
        async with self.sessions.begin() as db:
            (await db.get(InferenceUsage, "usage")).coverage_error = "inconsistent_response_terminal"
            db.add(Event(
                session_id="session", turn_id="turn", kind="failure_diagnostics",
                identity="failure-diagnostics:turn",
                content=self.recovery.service.database.security.seal({
                    "exception_chain": [{"type": "ApplicationError", "application_type": "ModelOverloadedError"}],
                }),
            ))
        evidence["record"].update(
            request_id="request", status="failure", endTime="2026-10-30T12:00:03+00:00",
            completion_tokens=0, total_tokens=13,
            metadata={"litellm_call_id": "request", "status": "failure", "spend_logs_metadata": None,
                      "attempted_retries": None, "attempted_fallbacks": None, "usage_object": {},
                      "billed_retry_attempt": False,
                      "error_information": {"error_code": "server_is_overloaded", "error_class": "InternalServerError"}},
        )
        return evidence

    async def test_overload_binds_only_the_subscription_route_and_retains_failure(self):
        evidence = await self.overload_evidence()
        budget = InferenceBudget(max_cost_usd=Decimal(10), tariffs=())
        async with self.sessions() as db:
            self.assertEqual((await read_standing_budget(db, budget)).unknown_dispatched_count, 1)
        self.assertTrue(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            self.assertTrue(included_attempt(vars(row), vars(usage)))
            self.assertEqual((row.status, usage.status, (await db.get(Turn, "turn")).status),
                             ("unknown", "interrupted", "failed"))
            self.assertEqual((usage.input_tokens, usage.output_tokens, usage.total_tokens), (None, None, None))
            self.assertEqual((row.cost_usd, usage.cost_usd, usage.cost_status), (None, None, "missing"))
            standing = await read_standing_budget(db, budget)
            self.assertEqual((standing.coverage, standing.excluded_subscription_requests, standing.remaining_usd),
                             ("complete", 1, Decimal(10)))
            event = await db.scalar(select(Event).where(Event.kind == "inference_included_route_reconciled"))
            receipt = json.loads(event.content)
            self.assertEqual(receipt["evidence"], "operator_verified_included_overload")
            self.assertEqual(receipt["previous_coverage_error"], "inconsistent_response_terminal")

    async def test_overload_refuses_conflicting_dispatch_usage_or_local_failure(self):
        evidence = await self.overload_evidence()
        for section, key, value in (
            ("included_route", "single_dispatch", False), ("included_route", "billing", "paid"),
            ("record", "request_id", "unrelated"), ("record", "status", "success"),
            ("record", "endTime", "2026-10-30T12:00:05+00:00"), ("record", "model_id", "foreign"),
            ("record", "spend", "0.01"), ("metadata", "billed_retry_attempt", 0),
            ("metadata", "attempted_retries", 1), ("metadata", "attempted_fallbacks", 1),
            ("metadata", "usage_object", {"completion_tokens": 1}),
            ("metadata", "error_information", {"error_code": "499", "error_class": "ClientDisconnected"}),
        ):
            with self.subTest(key=key):
                changed = copy.deepcopy(evidence)
                target = changed["record"]["metadata"] if section == "metadata" else changed[section]
                target[key] = value
                self.assertFalse(await self.recovery.reconcile_failed_response("request", changed, "d" * 64))
        changed = copy.deepcopy(evidence)
        changed["record"].update(completion_tokens=1, total_tokens=14)
        self.assertFalse(await self.recovery.reconcile_failed_response("request", changed, "d" * 64))
        async with self.sessions.begin() as db:
            marker = await db.scalar(select(Event).where(Event.kind == "failure_diagnostics"))
            marker.content = self.recovery.service.database.security.seal({"exception_chain": [{"type": "TimeoutError"}]})
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))

    async def test_included_disconnect_settles_only_coverage_not_delivery_or_local_tokens(self):
        evidence = await self.disconnect_evidence()
        budget = InferenceBudget(max_cost_usd=Decimal(10), tariffs=())
        async with self.sessions() as db:
            self.assertEqual((await read_standing_budget(db, budget)).unknown_dispatched_count, 1)
        self.assertTrue(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            self.assertEqual((row.status, usage.status, (await db.get(Turn, "turn")).status),
                             ("unknown", "interrupted", "failed"))
            self.assertEqual((usage.input_tokens, usage.output_tokens, usage.total_tokens), (None, None, None))
            self.assertEqual((row.cost_usd, usage.cost_usd, usage.cost_status), (None, None, "missing"))
            self.assertTrue(included_attempt(vars(row), vars(usage)))
            standing = await read_standing_budget(db, budget)
            self.assertEqual((standing.coverage, standing.excluded_subscription_requests, standing.remaining_usd),
                             ("complete", 1, Decimal(10)))
            event = (await db.scalars(select(Event))).one()
            self.assertEqual(json.loads(event.content)["evidence"], "operator_verified_included_disconnect")
            usage.receipt_key = "a" * 64
            await db.flush()
            self.assertEqual((await read_standing_budget(db, budget)).unknown_dispatched_count, 1)

    async def test_included_disconnect_requires_exact_terminal_and_paired_evidence(self):
        evidence = await self.disconnect_evidence()
        for section, key, value in (
            ("included_route", "single_dispatch", False), ("included_route", "billing", "unknown"),
            ("record", "endTime", "2026-10-30T12:00:03+00:00"), ("record", "model_id", "foreign"),
            ("record", "completion_tokens", 0), ("record", "total_tokens", 18), ("record", "spend", "0.01"),
            ("record", "status", "failure"), ("metadata", "error_information", None),
            ("metadata", "error_information", {"error_code": "499", "error_class": "Timeout"}),
            ("metadata", "spend_logs_metadata", {}), ("metadata", "litellm_call_id", None),
            ("metadata", "attempted_retries", 1), ("metadata", "attempted_retries", False),
            ("metadata", "usage_object", {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}),
            ("metadata", "unknown", True),
        ):
            with self.subTest(key=key):
                changed = copy.deepcopy(evidence)
                target = changed["record"]["metadata"] if section == "metadata" else changed[section]
                target[key] = value
                self.assertFalse(await self.recovery.reconcile_failed_response("request", changed, "d" * 64))
        async with self.sessions.begin() as db:
            (await db.get(InferenceUsage, "usage")).input_tokens = 13
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))

    async def test_included_reconciliation_refuses_unproven_routes_and_conflicting_ledger(self):
        evidence = await self.included_evidence()
        for section, key, value in (
            ("included_route", "billing", "paid"), ("included_route", "single_dispatch", 1),
            ("record", "spend", "0.001"), ("record", "spend", False), ("record", "status", "failure"),
            ("record", "prompt_tokens", 12), ("record", "model_group", "foreign"),
            ("record", "model_id", "other"), ("record", "startTime", "2026-10-30T11:59:00+00:00"),
            ("record", "endTime", "2026-10-30T12:00:05+00:00"),
        ):
            with self.subTest(key=key, value=value):
                changed = copy.deepcopy(evidence)
                changed[section][key] = value
                self.assertFalse(await self.recovery.reconcile_failed_response("request", changed, "d" * 64))
        no_proof = {key: value for key, value in evidence.items() if key != "included_route"}
        self.assertFalse(await self.recovery.reconcile_failed_response("request", no_proof, "d" * 64))
        for model, identity, field, changed_value in (
            (ProductInferenceRequest, "request", "reserved_usd", "1"),
            (ProductInferenceRequest, "request", "status", "unknown"),
            (InferenceUsage, "usage", "cost_usd", "0.1"),
            (InferenceUsage, "usage", "coverage_error", "conflict"),
            (InferenceUsage, "usage", "authority_id", "foreign"),
            (InferenceUsage, "usage", "provider", "litellm"),
            (Turn, "turn", "status", "running"),
        ):
            with self.subTest(field=field):
                async with self.sessions.begin() as db:
                    obj = await db.get(model, identity)
                    original = getattr(obj, field)
                    setattr(obj, field, changed_value)
                self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
                async with self.sessions.begin() as db:
                    setattr(await db.get(model, identity), field, original)
        self.recovery.service.route_scope = lambda route: ("other", "other")
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "d" * 64))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Event)), 0)

    async def test_a_stale_dispatch_is_finalized_after_the_bounded_timeout(self):
        async with self.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id="stale", request_key="stale-usage", logical_key="stale-logical",
                session_id="session", turn_id="turn", actor_id="actor", authority_version="a",
                model="test", gateway_scope="scope", key_hash="key", status="dispatching",
                owner_pid=1, owner_started="2026-10-30T12:00:00+00:00",
                created_at="2026-10-30T12:00:00+00:00",
            ))
            db.add(InferenceUsage(
                id="stale-usage", request_key="stale-usage", session_id="session", turn_id="turn",
                actor_id="actor", model="test", provider="litellm", provider_scope="scope",
                created_at="2026-10-30T12:00:00+00:00", status="pending",
            ))
        finalized = await self.recovery.finalize_stale_dispatch()
        self.assertEqual(finalized, 1)
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "stale")
            usage = await db.get(InferenceUsage, "stale-usage")
            self.assertEqual(row.status, "unknown")
            self.assertEqual(row.recovery_error, "dispatch_timeout")
            self.assertIsNotNone(row.finished_at)
            self.assertEqual(usage.status, "interrupted")
            self.assertEqual(usage.coverage_error, "dispatch_timeout")

    async def state(self):
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            count = await db.scalar(select(func.count()).select_from(Event))
            return row.status, usage.status, row.cost_usd, usage.cost_usd, row.finished_at, usage.finished_at, count

    async def pending_receipt(self):
        async with self.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            row.cost_usd = usage.cost_usd = None
            row.cost_source = usage.cost_source = None
            usage.cost_status = "missing"
            row.next_attempt_at = row.created_at
            return row

    async def test_private_receipt_recovers_cost_once_without_promoting_delivery(self):
        row = await self.pending_receipt()
        requests = []
        record = {**self.evidence["record"], "request_id": "gateway-spend-row"}

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            self.assertEqual((request.method, request.url.host, request.url.port, request.url.path),
                             ("GET", "litellm-admin.llm.svc", 9444, "/spend/logs/v2"))
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.assertEqual(request.url.params["api_key"], row.key_hash)
            self.assertEqual(request.url.params["request_id"], row.id)
            self.assertEqual(request.url.params["page_size"], "2")
            return httpx.Response(200, json={
                "data": [record], "total": 1, "page": 1, "page_size": 2,
                "total_pages": 1, "total_is_capped": False,
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await self.recovery.process(client, row)
            async with self.sessions() as db:
                settled = await db.get(ProductInferenceRequest, row.id)
                usage = await db.get(InferenceUsage, row.request_key)
            await self.recovery.process(client, settled)
        self.assertEqual(len(requests), 1)
        self.assertFalse(await self.recovery.settle(row, "gateway-spend-row", "0.5"))
        self.assertEqual((settled.status, usage.status), ("unknown", "interrupted"))
        self.assertEqual((settled.cost_usd, usage.cost_usd), ("0.25", "0.25"))
        self.assertEqual(settled.cost_receipt_id, "gateway-spend-row")
        self.assertEqual(settled.receipt_key, usage.receipt_key)
        self.assertEqual(settled.gateway_scope, row.gateway_scope)

    async def test_private_lookup_refuses_foreign_and_ambiguous_receipts(self):
        row = await self.pending_receipt()
        record = {**self.evidence["record"], "request_id": "gateway-spend-row"}
        for records, failure in (
            ([{**record, "api_key": "foreign"}], "scope_mismatch"),
            ([record, {**record, "request_id": "another-spend-row"}], "ambiguous_receipts"),
        ):
            with self.subTest(failure=failure):
                def respond(_request: httpx.Request, records=records) -> httpx.Response:
                    return httpx.Response(200, json={
                        "data": records, "total": len(records), "page": 1, "page_size": 2,
                        "total_pages": 1, "total_is_capped": False,
                    })

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    await self.recovery.process(client, row)
                async with self.sessions() as db:
                    saved = await db.get(ProductInferenceRequest, row.id)
                    usage = await db.get(InferenceUsage, row.request_key)
                self.assertEqual(saved.recovery_error, failure)
                self.assertIsNone(saved.cost_usd)
                self.assertIsNone(usage.cost_usd)
                self.assertEqual((saved.status, usage.status), ("unknown", "interrupted"))

    async def test_missing_receipt_origin_does_not_poll_the_generation_origin(self):
        await self.pending_receipt()
        self.recovery.service.settings.litellm_spend_recovery_base = ""
        before = await self.state()
        with patch.object(self.recovery, "recover_orphans", AsyncMock(return_value=0)), \
             patch.object(self.recovery, "_lookup", AsyncMock()) as lookup:
            self.assertEqual(await self.recovery.poll(client=object()), 0)
        lookup.assert_not_awaited()
        self.assertEqual(await self.state(), before)

    async def test_resume_ignores_terminal_unknown_but_blocks_pending(self):
        async with self.engine.begin() as conn:
            for table in (ProductDrainState.__table__, ProductDrainReceipt.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
        started = datetime(2026, 10, 30, tzinfo=UTC)
        owner = SimpleNamespace(role="worker", owner_pid=1, owner_started=started,
                                cluster_policy="c" * 64, role_policy="w" * 64)
        worker = SimpleNamespace(owner_pid=1, owner_started=started.isoformat(),
                                 source_policy=owner.cluster_policy, worker_policy=owner.role_policy,
                                 requested_drain=False)
        service = ProductDrainService(
            sessions=lambda: self.sessions, authority=lambda: owner, native_schema="native", task_queue="queue",
        )
        async with self.sessions.begin() as db:
            db.add(ProductDrainState(id=1, generation=1, paused=True, request_key="upgrade",
                                     request_fingerprint="a" * 64))
            db.add(ProductInferenceRequest(
                id="pending", request_key="pending-usage", logical_key="pending-logical",
                session_id="session", turn_id="turn", actor_id="actor", authority_version="a", model="test",
                gateway_scope="scope", key_hash="key", status="pending", owner_pid=1,
                owner_started=started.isoformat(), created_at=started.isoformat(),
            ))
        before = await self.state()
        with patch.object(service, "_live_workers", AsyncMock(return_value=[worker])), \
             patch.object(service, "_require_adoption_retired", AsyncMock()):
            for status in ("pending", "dispatching", "dispatched"):
                async with self.sessions.begin() as db:
                    (await db.get(ProductInferenceRequest, "pending")).status = status
                with self.subTest(status=status), self.assertRaises(ProductDrainError):
                    await service.request(paused=False, expected_generation=1, request_key="resume")
            async with self.sessions.begin() as db:
                pending = await db.get(ProductInferenceRequest, "pending")
                pending.status = "completed"
                (await db.get(InferenceUsage, "usage")).status = "pending"
            with self.assertRaises(ProductDrainError):
                await service.request(paused=False, expected_generation=1, request_key="resume")
            async with self.sessions.begin() as db:
                (await db.get(InferenceUsage, "usage")).status = "interrupted"
            receipt = await service.request(paused=False, expected_generation=1, request_key="resume")
        self.assertFalse(receipt["paused"])
        self.assertEqual(await self.state(), before)
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 2))

    async def test_candidate_upgrade_refuses_legacy_unfinished_pause_and_allows_deferred_wait(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import require_upgrade_work_settled

        async with self.engine.begin() as conn:
            for table in (ProductDrainState.__table__, ProductDrainReceipt.__table__, ProductDrainWorker.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
            await conn.execute(text("CREATE TABLE pg_stat_activity (pid INTEGER, backend_start TEXT)"))
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.workflow_id, turn.status = "taskonaut-turn-turn", "running"
            db.add(ProductDrainState(id=1, generation=1, paused=True, request_key="legacy-upgrade"))
            db.add(ProductDrainReceipt(
                turn_id="turn", generation=1, workflow_id="taskonaut-turn-turn", workflow_run_id="run",
                boundary="before_prepare", phase="parked",
            ))
        service = ProductDrainService(
            sessions=lambda: self.sessions, authority=lambda: None, native_schema="native", task_queue="queue",
        )
        status = await service.status()
        self.assertEqual((status["state"], status["counts"]["parked"], status["counts"]["unfinished"]),
                         ("drained", 1, 1))
        with self.assertRaisesRegex(InstallationError, "legacy maintenance pause"):
            require_upgrade_work_settled(status, "legacy-upgrade")
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result_accepted, turn.conversation = "waiting", True, "saved conversation"
            receipt = await db.get(ProductDrainReceipt, ("turn", 1))
            receipt.boundary = "deferred_waiting"
        status = await service.status()
        self.assertEqual((status["state"], status["counts"]["deferred"], status["counts"]["unfinished"]),
                         ("drained", 1, 0))
        require_upgrade_work_settled(status, "legacy-upgrade")

    async def test_planned_drain_resumes_with_only_verified_deferred_wait(self):
        from taskonaut.product_drain import PLANNED_PREFIX, planned_worker_id

        async with self.engine.begin() as conn:
            for table in (ProductDrainState.__table__, ProductDrainReceipt.__table__, ProductDrainWorker.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
            await conn.execute(text("CREATE TABLE pg_stat_activity (pid INTEGER, backend_start TEXT)"))
        started = datetime(2026, 10, 30, tzinfo=UTC)
        owner = SimpleNamespace(role="worker", owner_pid=1, owner_started=started,
                                cluster_policy="c" * 64, role_policy="w" * 64)
        worker = SimpleNamespace(id=planned_worker_id(1, started.isoformat()), owner_pid=1,
                                 owner_started=started.isoformat(), requested_drain=False,
                                 source_policy=owner.cluster_policy, worker_policy=owner.role_policy)
        service = ProductDrainService(
            sessions=lambda: self.sessions, authority=lambda: owner, native_schema="native", task_queue="queue",
        )
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.workflow_id, turn.status = "taskonaut-turn-turn", "waiting"
            turn.result_accepted, turn.conversation = True, "saved conversation"
            db.add(ProductDrainState(
                id=1, generation=2, paused=True, request_key=PLANNED_PREFIX + "intent",
                request_fingerprint="a" * 64,
            ))
            db.add(ProductDrainReceipt(
                turn_id="turn", generation=2, workflow_id="taskonaut-turn-turn", workflow_run_id="run",
                boundary="deferred_waiting", phase="parked",
            ))
        receipt = None
        with patch.object(service, "_live_workers", AsyncMock(return_value=[worker])), \
             patch.object(service, "_require_adoption_retired", AsyncMock()):
            receipt = await service.request(paused=False, expected_generation=2, request_key="resume")
        self.assertFalse(receipt["paused"])
        self.assertEqual(receipt["generation"], 3)

    async def test_reviewed_continuation_is_idle_only_for_maintenance(self):
        async with self.sessions.begin() as db:
            root = await db.get(Turn, "turn")
            root.finished_at = "2026-10-30T12:00:06+00:00"
            child = Turn(id="child", parent_turn=root.id, session_id=root.session_id, actor_id=root.actor_id,
                         request_key="continuation", request_fingerprint="child", prompt="fixture", model="test",
                         status="included", workflow_id="delivery-merge:submission")
            effect = Effect(id="effect", turn_id=child.id, session_id=root.session_id, actor_id=root.actor_id,
                            tool_name="merge", arguments="{}", fingerprint="fingerprint", resolution="sealed")
            db.add_all([child, effect])

            async def count():
                await db.flush()
                return (await ProductDrainService._unsettled(db, for_maintenance=True))[0]

            self.assertEqual(await count(), 1)
            effect.state = "reviewed_completed"
            self.assertEqual(await count(), 1)
            effect.settled_at = root.finished_at
            for state in ("reviewed_completed", "reviewed_not_executed"):
                effect.state = state
                self.assertEqual(await count(), 0)
                self.assertEqual((await ProductDrainService._unsettled(db))[0], 1)
            child.actor_id = "other"
            self.assertEqual(await count(), 1)
            child.actor_id = root.actor_id
            root.status = "running"
            self.assertEqual(await count(), 1)
            root.status = "completed"
            db.add(ComputerOperation(session_id=root.session_id, identity="active", expires_at=2**31 - 1))
            self.assertEqual(await count(), 1)

    async def test_target_drain_pins_source_health_schema_and_worker_before_closing_ingress(self):
        from taskonaut import deployment
        from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION

        source, target = "a" * 40, "b" * 40
        args = SimpleNamespace(source_revision=source, revision=target, timeout=5)
        values = {"TASKONAUT_BUILD_SHA": target, "TASKONAUT_PRODUCT_MODE": "existing"}
        state = {"revision": source, "phase": "initialized", "activation_pending": False,
                 "schemas": {"native": {"app_schema": PRODUCT_SCHEMA_VERSION}}}
        intent = {"request_key": "planned-drain-v1:test"}
        status = {"paused": False, "generation": 2, "workers": [{"pid": 1}]}
        drained = {"paused": True, "generation": 3, "state": "drained"}
        with (
            patch.object(deployment, "health", AsyncMock()) as health,
            patch.object(deployment.deployment_bootstrap, "verify", AsyncMock()) as verify,
            patch.object(deployment, "control_intent", return_value=intent),
            patch.object(deployment, "control", AsyncMock()) as control,
            patch.object(deployment, "reconcile_control", AsyncMock()) as request,
            patch.object(deployment, "confirms", return_value=True),
            patch.object(deployment, "read_state", return_value=copy.deepcopy(state)),
            patch.object(deployment, "ingress") as ingress,
            patch.object(deployment, "write_state") as write,
        ):
            for invalid, config in (
                ({**state, "revision": "c" * 40}, values),
                ({**state, "schemas": {}}, values),
                ({**state, "activation_pending": True}, values),
                (state, {**values, "TASKONAUT_BUILD_SHA": source}),
            ):
                with self.assertRaises(deployment.InstallationError):
                    await deployment.begin_upgrade(args, {}, invalid, config)
            health.assert_not_awaited()
            control.side_effect = [status, ProductDrainError("worker changed")]
            with self.assertRaises(ProductDrainError):
                await deployment.begin_upgrade(args, {}, state, values)
            for change in ({"paused": True}, {"generation": 3}, {"workers": [{"pid": 2}]}):
                control.side_effect = [status, {**status, **change}]
                with self.assertRaisesRegex(deployment.InstallationError, "changed during drain preflight"):
                    await deployment.begin_upgrade(args, {}, state, values)
            ingress.assert_not_called()
            write.assert_not_called()
            request.assert_not_awaited()
            control.side_effect = [status, status, drained]
            result = await deployment.begin_upgrade(args, {}, state, values)
            health.assert_awaited_with(values, expected_revision=source)
            verify.assert_awaited_with(values)
            control.assert_any_await(values, "status", intent=intent)
            request.assert_awaited_once_with(values, "request", intent)
            self.assertEqual(result, {"upgrade": "drained", "source": source, "target": target})

    async def test_recover_planned_drain_requires_exact_resume_and_records_new_intent_before_request(self):
        from taskonaut import deployment
        from taskonaut.product_drain import PLANNED_PREFIX, request_fingerprint
        from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION

        with tempfile.TemporaryDirectory() as work:
            environment = {"DATA_DIR": work}
            ingress = Path(work) / "ingress"
            ingress.mkdir()
            source, target, controller = "a" * 40, "b" * 40, "c" * 40
            worker = {"pid": 42, "backend_start": "2026-01-01T00:00:00+00:00",
                      "source_policy": "d" * 64, "worker_policy": "e" * 64}
            values = {"TASKONAUT_BUILD_SHA": controller, "TASKONAUT_PRODUCT_MODE": "existing",
                      "TASKONAUT_NATIVE_SCHEMA": "native", "TASKONAUT_NATIVE_TASK_QUEUE": "queue"}
            workers = [{**worker, "maintenance_drain": False}]
            intent = deployment.control_intent(values, {"generation": 6, "workers": workers}, PLANNED_PREFIX + "one")
            state = {"revision": source, "phase": "initialized", "activation_pending": False,
                     "schemas": {"native": {"app_schema": PRODUCT_SCHEMA_VERSION}},
                     "upgrade": {"source": source, "target": target, "phase": "requesting_drain",
                                 "intent": intent["request_key"], "drain_command": intent}}
            args = SimpleNamespace(source_revision=source, revision=target, controller_revision=controller,
                                   resumed_generation=8, state_sha256="f" * 64, timeout=5)
            status = {"workers": workers, "generation": 8, "paused": False, "state": "running",
                      "core": "pydantic-v1", "protocol": 1, "task_queue": "queue", "native_schema": "native",
                      "requester": {"pid": 42, "backend_start": worker["backend_start"]},
                      "request_key": "resume", "source_policy": worker["source_policy"],
                      "counts": {"queued": 0, "parked": 0, "deferred": 0, "unfinished": 0,
                                 "unsafe_turns": 0, "effects": 0, "requests": 0}}
            status["request_fingerprint"] = request_fingerprint(
                paused=False, expected_generation=7, request_key="resume", owner_pid=42,
                owner_started=worker["backend_start"], source_policy=worker["source_policy"],
                worker_policy=worker["worker_policy"], native_schema="native", task_queue="queue",
            )
            writes = []

            async def request(_values, command, recorded):
                self.assertEqual(command, "request")
                self.assertEqual(recorded, writes[0]["upgrade"]["drain_command"])
                self.assertEqual(recorded["expected_generation"], 8)
                self.assertEqual(recorded["expected_worker"], worker)
                self.assertNotEqual(recorded["request_key"], intent["request_key"])
                status.update(paused=True, generation=9, state="drained", request_key=recorded["request_key"])

            with (
                patch("taskonaut.runtime_operator.read_runtime_evidence", side_effect=lambda *_: copy.deepcopy(state)),
                patch.object(deployment, "read_state", return_value=state),
                patch.object(deployment, "configuration", return_value=values),
                patch.object(deployment, "health", AsyncMock()),
                patch.object(deployment.deployment_bootstrap, "verify", AsyncMock()),
                patch.object(deployment, "control", AsyncMock()) as control,
                patch.object(deployment, "require_resumed_checkpoint", AsyncMock()) as restored,
                patch.object(deployment, "reconcile_control", side_effect=request) as reconcile,
                patch.object(deployment, "write_state", side_effect=lambda _env, value: writes.append(copy.deepcopy(value))),
            ):
                for change in ({"generation": 10}, {"paused": True}, {"workers": [{**workers[0], "pid": 12}]},
                               {"request_fingerprint": "0" * 64}, {"counts": {**status["counts"], "parked": 1}}):
                    control.return_value = {**status, **change}
                    with self.assertRaises(deployment.InstallationError):
                        await deployment.recover_upgrade_drain(args, environment)
                control.return_value = status
                for field in ("revision", "controller_revision", "source_revision"):
                    with patch.object(args, field, "9" * 40), self.assertRaises(deployment.InstallationError):
                        await deployment.recover_upgrade_drain(args, environment)
                restored.side_effect = deployment.InstallationError("Wrong checkpoint")
                with self.assertRaisesRegex(deployment.InstallationError, "Wrong checkpoint"):
                    await deployment.recover_upgrade_drain(args, environment)
                restored.side_effect = None
                (ingress / "ready").touch()
                with self.assertRaises(deployment.InstallationError):
                    await deployment.recover_upgrade_drain(args, environment)
                (ingress / "ready").unlink()
                control.side_effect = [status, {**status, "generation": 9}]
                with self.assertRaises(deployment.InstallationError):
                    await deployment.recover_upgrade_drain(args, environment)
                self.assertFalse(writes)
                reconcile.assert_not_awaited()
                control.side_effect = None
                result = await deployment.recover_upgrade_drain(args, environment)
                self.assertEqual(result, {"upgrade": "drained", "source": source, "target": target})
                self.assertEqual(writes[-1]["upgrade"]["generation"], 9)
                self.assertEqual(writes[-1]["upgrade"]["previous_drain"]["command"], intent)
                self.assertEqual(writes[-1]["upgrade"]["previous_drain"]["resume"]["expected_generation"], 7)
                self.assertEqual(len(writes), 2)
                reconcile.assert_awaited_once()

    async def test_begin_upgrade_waits_for_pending_but_not_terminal_history(self):
        from taskonaut import deployment
        from taskonaut.product_drain import PLANNED_PREFIX, planned_worker_id

        async with self.engine.begin() as conn:
            for table in (ProductDrainState.__table__, ProductDrainReceipt.__table__, ProductDrainWorker.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
            await conn.execute(text("CREATE TABLE pg_stat_activity (pid INTEGER, backend_start TEXT)"))
        started = datetime(2026, 10, 30, tzinfo=UTC)
        owner = SimpleNamespace(role="worker", owner_pid=1, owner_started=started,
                                cluster_policy="c" * 64, role_policy="w" * 64)
        worker = SimpleNamespace(owner_pid=1, owner_started=started.isoformat(),
                                 source_policy=owner.cluster_policy, worker_policy=owner.role_policy,
                                 requested_drain=False, id=planned_worker_id(1, started.isoformat()))
        service = ProductDrainService(
            sessions=lambda: self.sessions, authority=lambda: owner, native_schema="native", task_queue="queue",
        )
        async with self.sessions.begin() as db:
            db.add(ProductDrainState(id=1, generation=0, paused=False, request_key="bootstrap",
                                     request_fingerprint="a" * 64))
            db.add(ProductInferenceRequest(
                id="pending", request_key="pending-usage", logical_key="pending-logical",
                session_id="session", turn_id="turn", actor_id="actor", authority_version="a", model="test",
                gateway_scope="scope", key_hash="key", status="pending", owner_pid=1,
                owner_started=started.isoformat(), created_at=started.isoformat(),
            ))
        before = await self.state()
        intent = {
            "protocol": 1, "core": "pydantic-v1", "native_schema": "native", "task_queue": "queue",
            "expected_generation": 0, "request_key": PLANNED_PREFIX + "upgrade",
            "expected_worker": {"pid": 1, "backend_start": started.isoformat(), "source_policy": owner.cluster_policy},
        }
        source, target = "a" * 40, "b" * 40
        installation = {
            "revision": source, "phase": "initialized",
            "upgrade": {"source": source, "target": target, "phase": "requesting_drain", "drain_command": intent},
        }
        observed = []

        async def status(_values, _command):
            current = await service.status()
            if current["paused"] and not observed:
                for status_name in ("pending", "dispatching", "dispatched"):
                    async with self.sessions.begin() as db:
                        (await db.get(ProductInferenceRequest, "pending")).status = status_name
                    check = await service.status()
                    self.assertEqual((check["state"], check["counts"]["requests"]), ("draining", 1))
                observed.append(current["state"])
                async with self.sessions.begin() as db:
                    (await db.get(ProductInferenceRequest, "pending")).status = "completed"
            elif current["paused"]:
                observed.append(current["state"])
            return current

        async def request(_values, _command, recorded):
            return await service.request(paused=True, expected_generation=0, request_key=recorded["request_key"])

        with patch.object(service, "_live_workers", AsyncMock(return_value=[worker])), \
             patch.object(deployment, "health", AsyncMock()), \
             patch.object(deployment, "control", side_effect=status), \
             patch.object(deployment, "reconcile_control", side_effect=request), \
             patch.object(deployment, "ingress"), patch.object(deployment, "write_state"):
            result = await deployment.begin_upgrade(
                SimpleNamespace(revision=target, source_revision=None, timeout=5), {}, installation,
                {"TASKONAUT_BUILD_SHA": source},
            )
        self.assertEqual(result["upgrade"], "drained")
        self.assertEqual(observed, ["draining", "drained"])
        self.assertEqual(await self.state(), before)

    async def test_poll_excludes_exact_carried_members_and_recovers_native_rows(self):
        self.recovery.carried_ids.return_value = frozenset({"carried"})
        async with self.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id="carried", request_key="carried-usage", logical_key="carried-logical",
                session_id="session", turn_id="turn", actor_id="actor",
                authority_version="a", model="test", gateway_scope="scope", key_hash="key",
                status="failed", created_at="2026-10-30T12:00:00+00:00",
                finished_at="2026-10-30T12:00:04+00:00", reserved_usd="0.5",
                next_attempt_at="2026-10-30T12:00:05+00:00", owner_pid=1,
                owner_started="2026-10-30T12:00:00+00:00",
            ))
            native = await db.get(ProductInferenceRequest, "request")
            native.cost_usd = None
            native.next_attempt_at = "2026-10-30T12:00:05+00:00"
        lookup = AsyncMock(side_effect=ReceiptError("not_found"))
        with patch.object(self.recovery, "recover_orphans", AsyncMock(return_value=0)), \
             patch.object(self.recovery, "_lookup", lookup):
            await self.recovery.poll(client=object())
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "carried")
            self.assertEqual((row.recovery_attempts, row.recovery_error, row.next_attempt_at),
                             (0, None, "2026-10-30T12:00:05+00:00"))
            native = await db.get(ProductInferenceRequest, "request")
            self.assertEqual(native.recovery_attempts, 1)
        self.assertEqual([call.args[1].id for call in lookup.await_args_list], ["request"])

    async def test_carried_direct_recovery_and_mutations_are_refused(self):
        self.recovery.carried_ids.return_value = frozenset({"request"})
        async with self.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, "request")
            row.cost_usd = None
            row.status = "dispatching"
        before = await self.state()
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
        lookup = AsyncMock()
        with patch.object(self.recovery, "_lookup", lookup):
            await self.recovery.process(object(), row)
        lookup.assert_not_awaited()
        await self.recovery.defer(row, "not_found")
        self.assertFalse(await self.recovery.settle(row, "new-receipt", "0.1"))
        await self.recovery._orphan(row)
        self.assertFalse(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))
        self.assertEqual(await self.state(), before)
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            self.assertEqual(row.recovery_attempts, 0)
            self.assertIsNone(row.recovery_error)
            self.assertIsNone(row.next_attempt_at)

    async def test_unverified_membership_stops_recovery_before_receipt_lookup(self):
        from taskonaut.deployment_config import InstallationError

        self.recovery.carried_ids.side_effect = InstallationError("Financial carry membership is unavailable.")
        lookup = AsyncMock()
        with patch.object(self.recovery, "_lookup", lookup), self.assertRaises(InstallationError):
            await self.recovery.poll(client=object())
        lookup.assert_not_awaited()

    async def test_recovery_of_a_withdrawn_model_still_requires_its_original_gateway_and_key(self):
        from taskonaut.inference_routes import SUBSCRIPTION_GATEWAY_SCOPE

        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            for scope in (("elsewhere", row.key_hash), (row.gateway_scope, "different")):
                self.recovery.service.scope = lambda bound=scope: bound
                self.assertFalse(self.recovery.matches(row))
            row.gateway_scope = SUBSCRIPTION_GATEWAY_SCOPE
            self.recovery.service.scope = lambda: (SUBSCRIPTION_GATEWAY_SCOPE, row.key_hash)
            self.assertFalse(self.recovery.matches(row))
        self.recovery.service.scope = lambda: ("scope", "key")
        self.assertTrue(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))

    async def test_exact_terminal_success_settles_interrupted_once_without_changing_charge(self):
        self.assertTrue(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))
        self.assertEqual(await self.state(), ("failed", "failed", "0.25", "0.25",
                         "2026-10-30T12:00:04+00:00", "2026-10-30T12:00:04+00:00", 1))
        self.assertFalse(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))
        self.assertEqual((await self.state())[-1], 1)

    async def test_native_drain_stays_closed_until_exact_reconciliation(self):
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 2))
        evidence = copy.deepcopy(self.evidence)
        evidence["record"]["status"] = "pending"
        self.assertFalse(await self.recovery.reconcile_failed_response("request", evidence, "a" * 64))
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 2))
        self.assertTrue(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 0))
            # The charged request still consumes the finite allowance.
            charged = await db.scalar(select(func.count()).select_from(ProductInferenceRequest).where(
                ProductInferenceRequest.status != "not_dispatched"))
            self.assertEqual(charged, 1)
            audit = json.loads((await db.scalar(select(Event))).content)
            self.assertEqual(audit["gateway_status"], "success")
            self.assertEqual(audit["response_delivery"], "interrupted")
            self.assertEqual(audit["status"], "failed")
            self.assertEqual(audit["cost"], "unchanged")

    async def retain_failed_tool_call(self, attempts=1):
        def clone(row, **updates):
            fields = {column.name: getattr(row, column.name) for column in row.__table__.columns}
            return type(row)(**{**fields, **updates})

        evidence = []
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.finished_at = "failed", "2026-10-30T12:00:06+00:00"
            turn.error, turn.conversation = "Review failed.", "retained transcript reference"
            db.add(Event(
                session_id=turn.session_id, turn_id=turn.id, kind="failure_diagnostics",
                identity=f"failure-diagnostics:{turn.id}",
                content=self.recovery.service.database.security.seal({
                    "exception_chain": [{"type": "ApplicationError", "application_type": "IncompleteToolCall"}],
                }),
            ))
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            row.reserved_usd = "0.5"
            row.cost_source = usage.cost_source = "response_usage"
            usage.operation = "inference"
            for index in range(attempts):
                request_id, key, gateway = ((f"request-{index}", f"usage-{index}", f"gateway-{index}")
                                            if index else ("request", "usage", "gateway"))
                receipt = hashlib.sha256(f"scope/key/{gateway}".encode()).hexdigest()
                if index:
                    db.add(clone(row, id=request_id, request_key=key, gateway_id=gateway,
                                 receipt_key=receipt, cost_receipt_id=gateway))
                    db.add(clone(usage, id=key, request_key=key, provider_request_id=gateway, receipt_key=receipt))
                else:
                    row.cost_receipt_id = gateway
                    row.receipt_key = usage.receipt_key = receipt
                projection = copy.deepcopy(self.evidence)
                projection["record"].update(
                    request_id=f"spend-log-{index}", litellm_call_id=gateway,
                    metadata={"spend_logs_metadata": {"taskonaut_request_id": request_id}},
                )
                evidence.append((request_id, projection))
        return evidence

    async def priced_failure_snapshot(self):
        async with self.sessions() as db:
            return {
                model.__tablename__: [
                    {column.name: getattr(row, column.name) for column in row.__table__.columns}
                    for row in (await db.scalars(select(model).order_by(model.id))).all()
                ] for model in (ProductInferenceRequest, InferenceUsage, Turn)
            }

    async def test_three_priced_tool_call_failures_unblock_drain_without_changing_history(self):
        evidence = await self.retain_failed_tool_call(attempts=3)
        before = await self.priced_failure_snapshot()
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 6))
            marker_before = (await db.scalar(select(Event))).content
        hashes = set()
        with tempfile.TemporaryDirectory() as directory:
            for remaining, (request_id, projection) in zip((4, 2, 0), evidence, strict=True):
                path = Path(directory) / f"{request_id}.json"
                raw = json.dumps(projection).encode()
                path.write_bytes(raw)
                expected_hash = hashlib.sha256(raw).hexdigest()
                hashes.add(expected_hash)
                retained = read_failure_evidence(str(path), expected_hash)
                self.assertTrue(await self.recovery.reconcile_failed_response(request_id, retained, expected_hash))
                self.assertFalse(await self.recovery.reconcile_failed_response(request_id, retained, expected_hash))
                async with self.sessions() as db:
                    self.assertEqual(await ProductDrainService._unsettled(db), (0, remaining))
        for model in (ProductInferenceRequest, InferenceUsage):
            for row in before[model.__tablename__]:
                row["status"] = "failed"
        self.assertEqual(await self.priced_failure_snapshot(), before)
        async with self.sessions() as db:
            records = (await db.scalars(select(Event).order_by(Event.id))).all()
        marker, *audit = records
        self.assertEqual(marker.kind, "failure_diagnostics")
        self.assertEqual(marker.content, marker_before)
        self.assertEqual(len(audit), 3)
        self.assertEqual({event.identity for event in audit}, {f"inference-response-failure:{r}" for r, _ in evidence})
        self.assertEqual({json.loads(event.content)["evidence_sha256"] for event in audit}, hashes)
        self.assertEqual({json.loads(event.content)["gateway_receipt_id"] for event in audit},
                         {item["record"]["request_id"] for _, item in evidence})
        for event in audit:
            data = json.loads(event.content)
            self.assertEqual(event.kind, "inference_response_failure_reconciled")
            self.assertEqual(data["evidence"], "operator_verified_gateway_terminal_incomplete_tool_call")
            self.assertEqual((data["cost"], data["response_delivery"]), ("unchanged", "interrupted"))

    async def test_priced_tool_call_recovery_refuses_different_failure_or_receipt(self):
        [(request, evidence)] = await self.retain_failed_tool_call()
        for field, value in (("spend", "0.26"), ("status", "pending"), ("api_key", "different"),
                             ("litellm_call_id", "foreign-request")):
            with self.subTest(field=field):
                changed = {**evidence, "record": {**evidence["record"], field: value}}
                try:
                    reconciled = await self.recovery.reconcile_failed_response(request, changed, "c" * 64)
                except ReceiptError:
                    reconciled = False
                self.assertFalse(reconciled)
        for model, key, field, value in (
            (Turn, "turn", "result", "retained answer"),
            (ProductInferenceRequest, "request", "reserved_usd", "0.24"),
            (InferenceUsage, "usage", "receipt_key", "f" * 64),
            (InferenceUsage, "usage", "response_id", "resp_saved"),
        ):
            with self.subTest(field=field):
                async with self.sessions.begin() as db:
                    row = await db.get(model, key)
                    original = getattr(row, field)
                    setattr(row, field, value)
                self.assertFalse(await self.recovery.reconcile_failed_response(request, evidence, "c" * 64))
                async with self.sessions.begin() as db:
                    setattr(await db.get(model, key), field, original)
        async with self.sessions.begin() as db:
            marker = await db.scalar(select(Event).where(Event.kind == "failure_diagnostics"))
            marker.content = self.recovery.service.database.security.seal({"exception_chain": [{"type": "TimeoutError"}]})
        self.assertFalse(await self.recovery.reconcile_failed_response(request, evidence, "c" * 64))
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 2))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Event)), 1)

    async def test_stopped_invalid_usage_can_recover_one_bounded_charge(self):
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            turn.status = "stopped"
            row.cost_usd = row.cost_source = usage.cost_usd = None
            row.reserved_usd = "0.5"
            usage.cost_status, usage.coverage_error = "missing", "invalid_usage_frame"
        for field, value in (("spend", "0"), ("spend", "0.51"), ("status", "pending"),
                             ("litellm_call_id", "other"), ("api_key", "other")):
            with self.subTest(field=field, value=value):
                evidence = copy.deepcopy(self.evidence)
                evidence["record"][field] = value
                before = await self.state()
                try:
                    reconciled = await self.recovery.reconcile_failed_response("request", evidence, "a" * 64)
                except ReceiptError:
                    reconciled = False
                self.assertFalse(reconciled)
                self.assertEqual(await self.state(), before)
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 2))
        self.assertTrue(await self.recovery.reconcile_failed_response("request", self.evidence, "b" * 64))
        self.assertFalse(await self.recovery.reconcile_failed_response("request", self.evidence, "b" * 64))
        self.assertEqual(await self.state(), ("failed", "failed", "0.25", "0.25",
                         "2026-10-30T12:00:04+00:00", "2026-10-30T12:00:04+00:00", 1))
        async with self.sessions() as db:
            self.assertEqual(await ProductDrainService._unsettled(db), (0, 0))
            turn = await db.get(Turn, "turn")
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            audit = json.loads((await db.scalar(select(Event))).content)
            self.assertEqual(turn.status, "stopped")
            self.assertEqual(row.reserved_usd, "0.5")
            self.assertEqual(usage.coverage_error, "invalid_usage_frame")
            self.assertEqual(usage.cost_status, "actual")
            self.assertEqual(row.cost_source, "gateway_recovery")
            self.assertEqual(row.cost_receipt_id, "request")
            self.assertTrue(row.receipt_key and row.receipt_key == usage.receipt_key)
            self.assertEqual((audit["cost"], audit["response_delivery"]), ("recovered", "interrupted"))
            self.assertEqual(audit["evidence_sha256"], "b" * 64)

    async def test_bad_evidence_and_ambiguous_native_state_do_not_settle(self):
        variants = [("gateway_scope", "other"), ("api_key", "other"), ("spend", "0.26"),
                    ("status", "pending"), ("endTime", "2026-10-30T11:00:00+00:00"),
                    ("litellm_call_id", "other"), ("metadata", {"taskonaut_request_id": "other"})]
        for field, value in variants:
            with self.subTest(field=field):
                evidence = copy.deepcopy(self.evidence)
                (evidence if field == "gateway_scope" else evidence["record"])[field] = value
                try:
                    result = await self.recovery.reconcile_failed_response("request", evidence, "a" * 64)
                except (ReceiptError, ValueError):
                    result = False
                self.assertFalse(result)
                self.assertEqual((await self.state())[:2], ("unknown", "interrupted"))
        for field, value in (("collected_at", "not-a-time"),
                             ("collected_at", "2099-01-01T00:00:00+00:00"),
                             ("endTime", "not-a-time"),
                             ("endTime", "2099-01-01T00:00:00+00:00")):
            with self.subTest(timestamp=field, value=value):
                evidence = copy.deepcopy(self.evidence)
                (evidence if field == "collected_at" else evidence["record"])[field] = value
                with self.assertRaises(ReceiptError):
                    await self.recovery.reconcile_failed_response("request", evidence, "a" * 64)
                self.assertEqual((await self.state())[:2], ("unknown", "interrupted"))
        for model, field, value in ((Turn, "status", "running"), (ProductInferenceRequest, "status", "dispatching"),
                                    (InferenceUsage, "cost_usd", None), (InferenceUsage, "coverage_error", "invalid")):
            async with self.sessions.begin() as db:
                row = await db.get(model, "turn" if model is Turn else "request" if model is ProductInferenceRequest else "usage")
                original = getattr(row, field)
                setattr(row, field, value)
            self.assertFalse(await self.recovery.reconcile_failed_response("request", self.evidence, "a" * 64))
            async with self.sessions.begin() as db:
                row = await db.get(model, "turn" if model is Turn else "request" if model is ProductInferenceRequest else "usage")
                setattr(row, field, original)
        self.assertEqual((await self.state())[-1], 0)

    async def test_existing_gateway_bad_request_reconciliation(self):
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            usage = await db.get(InferenceUsage, "usage")
            turn.status = "failed"
            usage.status = "failed"
        evidence = copy.deepcopy(self.evidence)
        evidence["record"].pop("spend")
        evidence["record"]["status"] = "failure"
        evidence["record"]["metadata"]["error_information"] = {
            "error_class": "BadRequestError", "error_code": "400"}
        self.assertTrue(await self.recovery.reconcile_failed_response("request", evidence, "a" * 64))
        self.assertEqual((await self.state())[:4], ("failed", "failed", "0.25", "0.25"))
