"""The repair may restore scheduler fields, never financial or identity fields."""

import copy
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import text

from taskonaut.deployment_config import InstallationError, read_state, write_state
from taskonaut.financial_carry import (
    REQUEST_COLUMNS,
    USAGE_COLUMNS,
    PinnedTarget,
    TargetSchemas,
    actual_database_identity,
    carry_pin_from_state,
)
from taskonaut.financial_carry_repair import repair_financial_recovery_metadata, scheduler_repairs


class SchedulerRepairTests(unittest.TestCase):
    def setUp(self):
        carried = dict.fromkeys(REQUEST_COLUMNS)
        carried.update(id="carried", request_key="key", recovery_attempts=0, reserved_usd="0.5",
                       next_attempt_at=None)
        native = dict.fromkeys(REQUEST_COLUMNS)
        native.update(id="native", request_key="native-key", recovery_attempts=0, reserved_usd=None,
                      next_attempt_at=None)
        usage = dict.fromkeys(USAGE_COLUMNS)
        usage.update(id="key", cost_usd="0.25")
        self.manifest = SimpleNamespace(
            carried_rows=[carried], requests=[carried, native], usage=[usage],
        )
        self.requests = [[carried[key] for key in REQUEST_COLUMNS], [native[key] for key in REQUEST_COLUMNS]]
        self.usage = [[usage[key] for key in USAGE_COLUMNS]]

    def change(self, key, value, row=0):
        self.requests[row][REQUEST_COLUMNS.index(key)] = value

    def test_only_the_two_scheduler_fields_on_imported_requests_are_restored(self):
        for row in (0, 1):
            self.change("recovery_attempts", 6, row)
            self.change("next_attempt_at", "2026-11-12T20:00:00+00:00", row)
        before = copy.deepcopy(self.requests)
        self.assertEqual(scheduler_repairs(self.manifest, self.requests, self.usage), [
            {"id": "carried", "recovery_attempts": 0, "next_attempt_at": None},
            {"id": "native", "recovery_attempts": 0, "next_attempt_at": None},
        ])
        self.assertEqual(self.requests, before, "planning must not mutate the supplied rows")

    def test_unchanged_rows_need_no_scheduler_update(self):
        self.assertEqual(scheduler_repairs(self.manifest, self.requests, self.usage), [])

    def test_every_other_changed_request_field_is_rejected(self):
        for index in (0, 1):
            for field in set(REQUEST_COLUMNS) - {"id", "recovery_attempts", "next_attempt_at"}:
                with self.subTest(row=index, field=field), self.assertRaises(InstallationError):
                    rows = copy.deepcopy(self.requests)
                    rows[index][REQUEST_COLUMNS.index(field)] = "different"
                    scheduler_repairs(self.manifest, rows, self.usage)

    def test_extra_missing_or_replaced_members_are_rejected(self):
        replaced = copy.deepcopy(self.requests)
        replaced[0][REQUEST_COLUMNS.index("id")] = "other"
        for rows in ([self.requests[0]], self.requests + self.requests, replaced):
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

    def target(self):
        return TargetSchemas(*self.schemas)

    async def installed(self):
        from test_financial_carry import document

        from taskonaut import financial_carry as module
        from taskonaut.financial_carry import install_financial_state, sha256, validate_document

        target = self.target()
        async with self.engine.connect() as connection:
            actual = await actual_database_identity(connection)
        payload = document(target=PinnedTarget(target.product_schema, target.native_schema, actual))
        manifest = validate_document(payload, sha256(payload), target=target)
        await install_financial_state(
            self.engine, self.environment, manifest=manifest,
            state_sha256=module._state_sha256(self.environment), target=target,
        )
        async with self.engine.begin() as connection:
            await connection.execute(text(
                f'DROP TABLE "{target.native_schema}".taskonaut_financial_carry_requests',
            ))
            await connection.execute(text(
                f'UPDATE "{target.native_schema}".taskonaut_product_inference_requests '
                "SET recovery_attempts=6,next_attempt_at='2026-11-12T20:00:00+00:00' "
                "WHERE id IN ('req-2', 'req-native')"
            ))
        return manifest, module._state_sha256(self.environment)

    async def repair(self, manifest, state_sha, expected=None):
        return await repair_financial_recovery_metadata(
            self.engine, self.environment, manifest=manifest, target=self.target(),
            installation_sha256=state_sha, task_queue="taskonaut-native-v1", expected_plan_sha256=expected,
        )

    async def test_real_plan_apply_restores_original_hashes_and_binds_only_the_subset(self):
        from taskonaut.financial_carry import carried_request_ids, verify_activation_carry

        manifest, state_sha = await self.installed()
        plan = await self.repair(manifest, state_sha)
        self.assertEqual(plan["repair_count"], 2)
        self.assertEqual(plan["carried_count"], 2)
        async with self.engine.connect() as connection:
            self.assertEqual(await connection.scalar(text(
                f'SELECT recovery_attempts FROM "{self.schemas[1]}".taskonaut_product_inference_requests '
                "WHERE id='req-2'"
            )), 6, "planning must not repair rows")
        result = await self.repair(manifest, state_sha, plan["plan_sha256"])
        self.assertEqual(result["financial_recovery_repair"], "applied")
        await verify_activation_carry(self.engine, read_state(self.environment), manifest.grant.budget, self.target())
        async with self.engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{self.schemas[1]}", pg_catalog'))
            pin = carry_pin_from_state(read_state(self.environment))
            self.assertEqual(await carried_request_ids(connection, pin=pin), frozenset({"req-1", "req-2"}))
            self.assertEqual(await connection.scalar(text(
                "SELECT count(*) FROM taskonaut_financial_carry_requests"
            )), 2)
        repeat = await self.repair(manifest, state_sha)
        self.assertEqual(repeat["repair_count"], 0)

    async def test_wrong_plan_and_binder_failure_leave_scheduler_rows_unchanged(self):
        manifest, state_sha = await self.installed()
        with self.assertRaises(InstallationError):
            await self.repair(manifest, state_sha, "f" * 64)
        plan = await self.repair(manifest, state_sha)
        with (
            patch(
                "taskonaut.financial_carry_repair.bind_carried_request_membership",
                side_effect=RuntimeError("fixture failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.repair(manifest, state_sha, plan["plan_sha256"])
        async with self.engine.connect() as connection:
            self.assertEqual(await connection.scalar(text(
                f'SELECT recovery_attempts FROM "{self.schemas[1]}".taskonaut_product_inference_requests '
                "WHERE id='req-2'"
            )), 6)
        self.assertEqual((await self.repair(manifest, state_sha))["plan_sha256"], plan["plan_sha256"])

    async def test_real_recovery_selectors_skip_the_subset_but_process_native_rows(self):
        from unittest.mock import AsyncMock

        from app.spend_recovery import ReceiptError
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from taskonaut.postgres import create_engine
        from taskonaut.product_inference import ProductInferenceRequest
        from taskonaut.product_inference_recovery import ProductInferenceRecovery

        manifest, state_sha = await self.installed()
        plan = await self.repair(manifest, state_sha)
        await self.repair(manifest, state_sha, plan["plan_sha256"])
        write_state(self.environment, {**read_state(self.environment), "activation_pending": False})
        native_schema = self.schemas[1]
        native_engine = create_engine(self.url, connect_args={
            "server_settings": {"search_path": f"{native_schema},pg_catalog"},
        })
        try:
            sessions = async_sessionmaker(native_engine, expire_on_commit=False)
            recovery = ProductInferenceRecovery(SimpleNamespace(
                database=SimpleNamespace(sessions=sessions, settings=SimpleNamespace(
                    route_for=lambda _: SimpleNamespace(transport="litellm", protocol="responses", decision_bound=None),
                    product_mode="existing",
                    installation_root=Path(self.environment["DATA_DIR"]),
                    data_dir=Path(self.environment["DATA_DIR"]),
                )),
                settings=SimpleNamespace(litellm_spend_recovery_enabled=True,
                                         litellm_spend_recovery_base="https://receipts.example.test"),
                scope=lambda: ("gateway", "k" * 64),
            ))
            async with sessions.begin() as db:
                for request_id in ("req-2", "req-native"):
                    row = await db.get(ProductInferenceRequest, request_id)
                    row.next_attempt_at = "2026-11-01T00:00:00+00:00"
            lookup = AsyncMock(side_effect=ReceiptError("not_found"))
            with patch.object(recovery, "_lookup", lookup):
                self.assertEqual(await recovery.poll(client=object()), 1)
            self.assertEqual([call.args[1].id for call in lookup.await_args_list], ["req-native"])
            async with sessions() as db:
                native_row = await db.get(ProductInferenceRequest, "req-native")
                self.assertEqual(native_row.recovery_attempts, 1)
                carried = await db.get(ProductInferenceRequest, "req-2")
                self.assertEqual(carried.recovery_attempts, 0)
                self.assertEqual(carried.next_attempt_at, "2026-11-01T00:00:00+00:00")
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
        native_schema = self.schemas[1]

        async def hold(connection, manifest, schema):
            entered.set()
            await release.wait()
            await bind_carried_request_membership(connection, manifest, schema)

        with patch("taskonaut.financial_carry_repair.bind_carried_request_membership", side_effect=hold):
            task = asyncio.create_task(self.repair(manifest, state_sha, plan["plan_sha256"]))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                for statement in (
                    f'UPDATE "{native_schema}"."{ProductDrainState.__tablename__}" SET paused=false WHERE id=1',
                    (
                        f'UPDATE "{native_schema}".taskonaut_product_inference_requests '
                        "SET reserved_usd='0' WHERE id='req-2'"
                    ),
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
