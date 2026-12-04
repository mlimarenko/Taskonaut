"""The repair may restore scheduler fields, never financial or identity fields."""

import copy
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import text

from taskonaut.deployment_config import InstallationError
from taskonaut.financial_carry import REQUEST_COLUMNS, USAGE_COLUMNS
from taskonaut.financial_carry_repair import repair_financial_recovery_metadata, scheduler_repairs


class SchedulerRepairTests(unittest.TestCase):
    def setUp(self):
        request = dict.fromkeys(REQUEST_COLUMNS)
        request.update(id="carried", request_key="key", recovery_attempts=0, reserved_usd="0.5")
        usage = dict.fromkeys(USAGE_COLUMNS)
        usage.update(id="key", cost_usd="0.25")
        self.manifest = SimpleNamespace(requests=[request], usage=[usage])
        self.requests = [[request[key] for key in REQUEST_COLUMNS]]
        self.usage = [[usage[key] for key in USAGE_COLUMNS]]

    def change(self, key, value):
        self.requests[0][REQUEST_COLUMNS.index(key)] = value

    def test_only_the_two_scheduler_fields_are_restored(self):
        self.change("recovery_attempts", 6)
        self.change("next_attempt_at", "2026-11-12T20:00:00+00:00")
        before = copy.deepcopy(self.requests)
        self.assertEqual(scheduler_repairs(self.manifest, self.requests, self.usage), [
            {"id": "carried", "recovery_attempts": 0, "next_attempt_at": None},
        ])
        self.assertEqual(self.requests, before, "planning must not mutate the supplied rows")

    def test_unchanged_rows_need_no_scheduler_update(self):
        self.assertEqual(scheduler_repairs(self.manifest, self.requests, self.usage), [])

    def test_every_other_changed_request_field_is_rejected(self):
        for field in set(REQUEST_COLUMNS) - {"id", "recovery_attempts", "next_attempt_at"}:
            with self.subTest(field=field):
                rows = copy.deepcopy(self.requests)
                rows[0][REQUEST_COLUMNS.index(field)] = "different"
                with self.assertRaises(InstallationError):
                    scheduler_repairs(self.manifest, rows, self.usage)

    def test_extra_missing_or_replaced_members_are_rejected(self):
        replaced = copy.deepcopy(self.requests)
        replaced[0][REQUEST_COLUMNS.index("id")] = "other"
        for rows in ([], self.requests + self.requests, replaced):
            with self.subTest(rows=len(rows)), self.assertRaises(InstallationError):
                scheduler_repairs(self.manifest, rows, self.usage)

    def test_any_usage_change_is_rejected(self):
        self.usage[0][USAGE_COLUMNS.index("cost_usd")] = "0"
        with self.assertRaises(InstallationError):
            scheduler_repairs(self.manifest, self.requests, self.usage)

    def test_decreasing_attempt_counter_is_rejected(self):
        self.change("recovery_attempts", -1)
        with self.assertRaises(InstallationError):
            scheduler_repairs(self.manifest, self.requests, self.usage)


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class PostgresRepairTests(unittest.IsolatedAsyncioTestCase):
    from test_financial_carry import PostgresCarryTests

    asyncSetUp = PostgresCarryTests.asyncSetUp
    _dispose = PostgresCarryTests._dispose

    async def installed(self):
        from taskonaut.financial_carry import (
            _state_sha256,
            install_financial_state,
            sha256,
            validate_document,
        )

        from test_financial_carry import document

        payload = document()
        payload["tables"]["taskonaut_product_inference_requests"]["rows"][0][REQUEST_COLUMNS.index("status")] = "completed"
        payload["tables"]["taskonaut_inference_usage"]["rows"][0][USAGE_COLUMNS.index("status")] = "completed"
        payload["tables"]["taskonaut_product_inference_requests"]["rows"][1][REQUEST_COLUMNS.index("next_attempt_at")] = "2026-11-07T00:00:01+00:00"
        manifest = validate_document(payload, sha256(payload))
        await install_financial_state(
            self.engine, self.environment, manifest=manifest, state_sha256=_state_sha256(self.environment),
        )
        async with self.engine.begin() as connection:
            await connection.execute(text('DROP TABLE taskonaut_native.taskonaut_financial_carry_requests'))
            await connection.execute(text(
                "UPDATE taskonaut_native.taskonaut_product_inference_requests "
                "SET recovery_attempts=6,next_attempt_at='2026-11-12T20:00:00+00:00' WHERE id='req-2'"
            ))
        return manifest, _state_sha256(self.environment)

    async def repair(self, manifest, state_sha, expected=None):
        return await repair_financial_recovery_metadata(
            self.engine, self.environment, manifest=manifest, installation_sha256=state_sha,
            task_queue="taskonaut-native-v1", expected_plan_sha256=expected,
        )

    async def test_real_plan_apply_restores_original_hashes_and_binds_membership(self):
        from taskonaut.deployment_config import read_state
        from taskonaut.financial_carry import carried_request_ids, verify_activation_carry

        manifest, state_sha = await self.installed()
        plan = await self.repair(manifest, state_sha)
        self.assertEqual(plan["repair_count"], 1)
        async with self.engine.connect() as connection:
            self.assertEqual(await connection.scalar(text(
                "SELECT recovery_attempts FROM taskonaut_native.taskonaut_product_inference_requests WHERE id='req-2'"
            )), 6, "planning must not repair rows")
        result = await self.repair(manifest, state_sha, plan["plan_sha256"])
        self.assertEqual(result["financial_recovery_repair"], "applied")
        await verify_activation_carry(self.engine, read_state(self.environment), manifest.grant.budget)
        async with self.engine.begin() as connection:
            await connection.execute(text('SET LOCAL search_path TO taskonaut_native, pg_catalog'))
            self.assertEqual(await carried_request_ids(connection), frozenset({"req-1", "req-2"}))
        repeat = await self.repair(manifest, state_sha)
        self.assertEqual(repeat["repair_count"], 0)

    async def test_wrong_plan_and_binder_failure_leave_scheduler_rows_unchanged(self):
        manifest, state_sha = await self.installed()
        with self.assertRaises(InstallationError):
            await self.repair(manifest, state_sha, "f" * 64)
        plan = await self.repair(manifest, state_sha)
        with (
            patch("taskonaut.financial_carry.bind_carried_request_membership", side_effect=RuntimeError("fixture failure")),
            self.assertRaises(RuntimeError),
        ):
            await self.repair(manifest, state_sha, plan["plan_sha256"])
        async with self.engine.connect() as connection:
            self.assertEqual(await connection.scalar(text(
                "SELECT recovery_attempts FROM taskonaut_native.taskonaut_product_inference_requests WHERE id='req-2'"
            )), 6)
        self.assertEqual((await self.repair(manifest, state_sha))["plan_sha256"], plan["plan_sha256"])

    async def test_real_recovery_selectors_skip_carried_rows_but_process_native_rows(self):
        from unittest.mock import AsyncMock

        from app.spend_recovery import ReceiptError
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from taskonaut.postgres import create_engine
        from taskonaut.product_inference import ProductInferenceRequest
        from taskonaut.product_inference_recovery import ProductInferenceRecovery

        manifest, state_sha = await self.installed()
        plan = await self.repair(manifest, state_sha)
        await self.repair(manifest, state_sha, plan["plan_sha256"])
        native_engine = create_engine(self.url, connect_args={"server_settings": {"search_path": "taskonaut_native,pg_catalog"}})
        try:
            sessions = async_sessionmaker(native_engine, expire_on_commit=False)
            recovery = ProductInferenceRecovery(SimpleNamespace(
                database=SimpleNamespace(sessions=sessions, settings=SimpleNamespace(
                    route_for=lambda _: SimpleNamespace(transport="litellm", protocol="responses", decision_bound=None))),
                settings=SimpleNamespace(litellm_spend_recovery_enabled=True), scope=lambda: ("gateway", "k" * 64),
            ))
            native = {**manifest.requests[1], "id": "native", "request_key": "native-key", "receipt_key": "native-receipt"}
            async with sessions.begin() as db:
                db.add(ProductInferenceRequest(**native))
            lookup = AsyncMock(side_effect=ReceiptError("not_found"))
            with patch.object(recovery, "_lookup", lookup):
                self.assertEqual(await recovery.poll(client=object()), 1)
            self.assertEqual([call.args[1].id for call in lookup.await_args_list], ["native"])
            async with sessions.begin() as db:
                native_row = await db.get(ProductInferenceRequest, "native")
                self.assertEqual(native_row.recovery_attempts, 1)
                native_row.status = "dispatching"
                native_row.owner_pid = 2147483647
            self.assertEqual(await recovery.recover_orphans(), 1)
            async with sessions() as db:
                self.assertEqual((await db.get(ProductInferenceRequest, "native")).status, "unknown")
                carried = await db.get(ProductInferenceRequest, "req-2")
                self.assertEqual(carried.recovery_attempts, 0)
                self.assertEqual(carried.next_attempt_at, manifest.requests[1]["next_attempt_at"])
        finally:
            await native_engine.dispose()

    async def test_apply_holds_control_and_financial_write_fences_until_commit(self):
        import asyncio

        from sqlalchemy.exc import DBAPIError

        from taskonaut.financial_carry import bind_carried_request_membership
        from taskonaut.product_drain_models import ProductDrainState

        manifest, state_sha = await self.installed()
        plan = await self.repair(manifest, state_sha)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(connection, manifest):
            entered.set()
            await release.wait()
            await bind_carried_request_membership(connection, manifest)

        with patch("taskonaut.financial_carry.bind_carried_request_membership", side_effect=hold):
            task = asyncio.create_task(self.repair(manifest, state_sha, plan["plan_sha256"]))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                for statement in (
                    f'UPDATE taskonaut_native."{ProductDrainState.__tablename__}" SET paused=false WHERE id=1',
                    "UPDATE taskonaut_native.taskonaut_product_inference_requests SET reserved_usd='0' WHERE id='req-2'",
                ):
                    async with self.engine.connect() as connection:
                        transaction = await connection.begin()
                        await connection.execute(text("SET LOCAL lock_timeout = '100ms'"))
                        with self.assertRaises(DBAPIError) as caught:
                            await connection.execute(text(statement))
                        self.assertEqual(caught.exception.orig.sqlstate, "55P03")
                        await transaction.rollback()
            finally:
                release.set()
                result = await asyncio.wait_for(task, timeout=5)
            self.assertEqual(result["financial_recovery_repair"], "applied")
