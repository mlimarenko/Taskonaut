"""Recovery must settle only exact independently evidenced response failures."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.spend_recovery import ReceiptError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import ComputerOperation, Effect, Event, Turn
from taskonaut.product_drain import ProductDrainService
from taskonaut.product_inference import ProductInferenceRequest
from taskonaut.product_inference_recovery import ProductInferenceRecovery


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            for table in (Turn.__table__, ProductInferenceRequest.__table__, InferenceUsage.__table__,
                          Event.__table__, Effect.__table__, ComputerOperation.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        database = SimpleNamespace(sessions=self.sessions, settings=SimpleNamespace(
            route_for=lambda _: SimpleNamespace(transport="litellm")))
        self.recovery = ProductInferenceRecovery(SimpleNamespace(
            database=database, settings=SimpleNamespace(litellm_spend_recovery_enabled=True),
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

    async def state(self):
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "request")
            usage = await db.get(InferenceUsage, "usage")
            count = await db.scalar(select(func.count()).select_from(Event))
            return row.status, usage.status, row.cost_usd, usage.cost_usd, row.finished_at, usage.finished_at, count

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
