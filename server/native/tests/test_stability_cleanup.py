"""Tests for verified zero-cost failure recovery and session maintenance."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from app.spend_recovery import ReceiptError, receipt, receipt_identity
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.database import Database
from taskonaut.goal_models import Goal
from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Effect, Event, Session, SessionPreference, Turn, User
from taskonaut.product_inference import ProductInferenceRequest, read_standing_budget
from taskonaut.product_inference_recovery import ProductInferenceRecovery
from taskonaut.settings import Settings


def _spend_payload(record: dict) -> dict:
    return {"data": [record], "total": 1, "page": 1, "page_size": 2, "total_pages": 1, "total_is_capped": False}


class ZeroCostFailureReceiptTests(unittest.TestCase):
    def _row(self) -> dict:
        return {"id": "req-1", "gateway_id": "", "key_hash": "k" * 64}

    def _base(self, **overrides) -> dict:
        record = {
            "request_id": "gw-1",
            "api_key": "k" * 64,
            "status": "failure",
            "spend": Decimal("0"),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "metadata": {
                "taskonaut_request_id": "req-1",
                "error_information": {"error_class": "ProxyRateLimitError", "error_code": "429"},
            },
        }
        record.update(overrides)
        return record

    def test_accepts_verified_zero_token_failure(self):
        self.assertEqual(receipt(_spend_payload(self._base()), self._row()), ("gw-1", "0"))
        no_counts = self._base()
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            no_counts.pop(key)
        self.assertEqual(receipt(_spend_payload(no_counts), self._row()), ("gw-1", "0"))

    def test_rejects_unverified_zero_cases(self):
        cases = [
            self._base(status="success"),
            self._base(prompt_tokens=10, total_tokens=10),
            self._base(completion_tokens=1, total_tokens=1),
            self._base(prompt_tokens=False),
            self._base(metadata={"taskonaut_request_id": "req-1"}),
            self._base(metadata={"taskonaut_request_id": "req-1", "error_information": {}}),
        ]
        for record in cases:
            with self.subTest(record=record):
                with self.assertRaises(ReceiptError) as ctx:
                    receipt(_spend_payload(record), self._row())
                self.assertEqual(str(ctx.exception), "unverified_zero")

    def test_receipt_identity_allows_pre_upstream_422_random_call_id(self):
        row = {"id": "req-422", "gateway_id": "", "key_hash": "k" * 64}
        valid = {
            "request_id": "rand-uuid-1",
            "api_key": "k" * 64,
            "status": "failure",
            "metadata": {
                "litellm_call_id": "rand-uuid-1",
                "spend_logs_metadata": {"taskonaut_request_id": "req-422"},
                "error_information": {"error_class": "BudgetExceededError", "error_code": "422"},
            },
        }
        self.assertEqual(receipt_identity(valid, row)["request_id"], "rand-uuid-1")

        # Non-empty gateway_id that differs must still fail.
        with self.assertRaises(ReceiptError) as ctx:
            receipt_identity(valid, {**row, "gateway_id": "gw-other"})
        self.assertEqual(str(ctx.exception), "conflicting_identifiers")

        # Foreign litellm_call_id != request_id must still fail.
        foreign_call = json.loads(json.dumps(valid))
        foreign_call["metadata"]["litellm_call_id"] = "other-uuid"
        with self.assertRaises(ReceiptError) as ctx:
            receipt_identity(foreign_call, row)
        self.assertEqual(str(ctx.exception), "conflicting_identifiers")

        # Non-failure status must still fail.
        non_failure = json.loads(json.dumps(valid))
        non_failure["status"] = "success"
        with self.assertRaises(ReceiptError) as ctx:
            receipt_identity(non_failure, row)
        self.assertEqual(str(ctx.exception), "conflicting_identifiers")


class RecoveryAndSessionMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            for table in (
                User.__table__, Session.__table__, SessionPreference.__table__, Turn.__table__,
                Goal.__table__, Effect.__table__, ProductInferenceRequest.__table__,
                InferenceUsage.__table__, Event.__table__,
            ):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.settings = Settings(_env_file=None)
        self.db = SimpleNamespace(sessions=self.sessions, settings=self.settings)

    async def asyncTearDown(self):
        await self.engine.dispose()

    def _recovery(self) -> ProductInferenceRecovery:
        service = SimpleNamespace(
            database=self.db,
            settings=SimpleNamespace(
                litellm_spend_recovery_enabled=True,
                litellm_spend_recovery_base="http://litellm-admin.llm.svc:9444",
                litellm_api_key="sk-test",
            ),
            scope=lambda: ("gw-scope", "k" * 64),
        )
        return ProductInferenceRecovery(service)

    async def _seed_request(self, *, status="failed", recovery_error="unverified_zero", next_attempt_at=None):
        created = "2026-12-15T06:52:36+00:00"
        finished = "2026-12-15T06:52:42+00:00"
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            db.add(Session(id="s1", owner_id="u1", model="m1", status="failed", updated_at=finished))
            db.add(Turn(
                id="t1", session_id="s1", actor_id="u1", request_key="rk1",
                request_fingerprint="f" * 64, prompt="hi", model="m1",
                status="failed", workflow_id="wf-1", created_at=created, finished_at=finished,
            ))
            db.add(ProductInferenceRequest(
                id="req-z", request_key="rk-z", logical_key="lk-z", session_id="s1", turn_id="t1",
                actor_id="u1", authority_version=1, model="openai-api-gpt-6.1-sol",
                gateway_scope="gw-scope", key_hash="k" * 64, status=status,
                gateway_id=None, reserved_usd="1.130496", created_at=created, finished_at=finished,
                recovery_attempts=1, recovery_error=recovery_error, next_attempt_at=next_attempt_at,
                owner_pid=1, owner_started=created,
            ))
            db.add(InferenceUsage(
                id="rk-z", request_key="rk-z", session_id="s1", turn_id="t1",
                actor_id="u1", model="openai-api-gpt-6.1-sol", provider="litellm",
                provider_scope="gw-scope", operation="inference", status="failed",
                cost_status="missing", created_at=created, finished_at=finished,
            ))

    async def test_poll_readmits_parked_unverified_zero_and_releases_reservation(self):
        await self._seed_request()
        recovery = self._recovery()
        budget = InferenceBudget.model_validate({
            "max_cost_usd": "100",
            "since": "2026-11-06T00:00:00Z",
            "tariffs": [{"alias": "openai-api-gpt-6.1-sol", "input_usd_per_million": "2", "output_usd_per_million": "10"}],
        })
        payload = _spend_payload({
            "request_id": "gw-z",
            "api_key": "k" * 64,
            "status": "failure",
            "spend": Decimal("0"),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "metadata": {
                "taskonaut_request_id": "req-z",
                "error_information": {"error_class": "ProxyRateLimitError", "error_code": "429"},
            },
        })

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=json.loads(json.dumps(payload, default=str)))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch("taskonaut.financial_carry.protected_financial_state", return_value={}),
                patch.object(recovery, "carried_ids", AsyncMock(return_value=frozenset())),
                patch.object(recovery, "recover_orphans", AsyncMock(return_value=0)),
                patch.object(recovery, "finalize_stale_dispatch", AsyncMock(return_value=0)),
            ):
                count = await recovery.poll(client)
        self.assertEqual(count, 1)
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "req-z")
            usage = await db.get(InferenceUsage, "rk-z")
            self.assertEqual(row.cost_usd, "0")
            self.assertEqual(usage.cost_usd, "0")
            self.assertEqual(usage.cost_status, "actual")
            self.assertIsNone(row.recovery_error)
            standing = await read_standing_budget(db, budget)
            self.assertEqual(standing.open_reservations_usd, Decimal("0"))
            self.assertEqual(standing.unknown_dispatched_count, 0)
            self.assertEqual(standing.remaining_usd, Decimal("100"))

    async def test_operator_reconcile_gateway_zero_cost_failure(self):
        await self._seed_request()
        recovery = self._recovery()
        evidence = {
            "format": 1,
            "source": "litellm_database_readonly",
            "gateway_scope": "gw-scope",
            "gateway_pod_uid": "00000000-0000-4000-8000-000000000001",
            "collected_at": "2026-12-19T10:00:00+00:00",
            "record": {
                "request_id": "gw-500",
                "api_key": "k" * 64,
                "litellm_call_id": None,
                "status": "failure",
                "spend": "0",
                "prompt_tokens": 11580,
                "completion_tokens": 0,
                "total_tokens": 11580,
                "endTime": "2026-12-15T06:52:43+00:00",
                "metadata": {
                    "spend_logs_metadata": {"taskonaut_request_id": "req-z"},
                    "error_information": {"error_class": "InternalServerError", "error_code": "500"},
                },
            },
        }
        with patch.object(recovery, "carried_ids", AsyncMock(return_value=frozenset())):
            bad = json.loads(json.dumps(evidence))
            bad["record"]["completion_tokens"] = 5
            self.assertFalse(await recovery.reconcile_failed_response("req-z", bad, "a" * 64))
            self.assertTrue(await recovery.reconcile_failed_response("req-z", evidence, "a" * 64))
        async with self.sessions() as db:
            row = await db.get(ProductInferenceRequest, "req-z")
            self.assertEqual(row.cost_usd, "0")
            self.assertEqual(row.cost_source, "gateway_recovery")

    async def test_heal_orphaned_running_and_archive_stale_sessions(self):
        ref = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
        iso = lambda hours: (ref - timedelta(hours=hours)).isoformat()  # noqa: E731
        database = object.__new__(Database)
        database.sessions = self.sessions
        database.settings = self.settings
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            # Stuck running (should heal to idle and backfill included turn finished_at)
            db.add(Session(id="stuck", owner_id="u1", model="m1", surface="web", status="running", updated_at=iso(10)))
            db.add(Turn(
                id="t-inc", session_id="stuck", actor_id="u1", request_key="r1",
                request_fingerprint="a" * 64, prompt="p", model="m1", status="included",
                workflow_id="wf-inc", created_at=iso(11), finished_at=None,
            ))
            # Running with active turn (must NOT heal)
            db.add(Session(id="busy", owner_id="u1", model="m1", surface="web", status="running", updated_at=iso(10)))
            db.add(Turn(
                id="t-run", session_id="busy", actor_id="u1", request_key="r2",
                request_fingerprint="b" * 64, prompt="p", model="m1", status="running",
                workflow_id="wf-run", created_at=iso(10),
            ))
            # Stale automation failed (25h > 24h) -> archive
            db.add(Session(id="auto-fail-old", owner_id="u1", model="m1", surface="automation", status="failed", updated_at=iso(25)))
            # Fresh automation failed (12h < 24h) -> keep
            db.add(Session(id="auto-fail-new", owner_id="u1", model="m1", surface="automation", status="failed", updated_at=iso(12)))
            # Stale web failed (80h > 48h) -> archive
            db.add(Session(id="web-fail-old", owner_id="u1", model="m1", surface="web", status="failed", updated_at=iso(80)))
            # Stale web failed with paused goal -> keep (paused/blocked/active goals block archival)
            db.add(Session(id="web-fail-goal", owner_id="u1", model="m1", surface="web", status="failed", updated_at=iso(100)))
            db.add(Goal(
                session_id="web-fail-goal", owner_id="u1", auth_version=1,
                objective="paused", status="paused", model="m1", grants_key="g",
            ))
            # Stale web idle with active goal -> keep
            db.add(Session(id="web-active-goal", owner_id="u1", model="m1", surface="web", status="idle", updated_at=iso(200)))
            db.add(Goal(
                session_id="web-active-goal", owner_id="u1", auth_version=1,
                objective="keep", status="active", model="m1", grants_key="g",
            ))
            # Deleted session with blocked zombie goal -> clear goal
            db.add(Session(id="deleted-sess", owner_id="u1", model="m1", surface="web", status="stopped", deleted=True, updated_at=iso(200)))
            db.add(Goal(
                session_id="deleted-sess", owner_id="u1", auth_version=1,
                objective="zombie", status="blocked", model="m1", grants_key="g",
            ))
            # Stale web failed with waiting approval turn -> keep
            db.add(Session(id="web-fail-wait", owner_id="u1", model="m1", surface="web", status="failed", updated_at=iso(100)))
            db.add(Turn(
                id="t-wait", session_id="web-fail-wait", actor_id="u1", request_key="r3",
                request_fingerprint="c" * 64, prompt="p", model="m1", status="waiting",
                workflow_id="wf-wait", created_at=iso(100),
            ))
            # Stale web idle (200h > 168h) -> archive
            db.add(Session(id="web-idle-old", owner_id="u1", model="m1", surface="web", status="idle", updated_at=iso(200)))
            # Recent web idle (100h < 168h) -> keep
            db.add(Session(id="web-idle-new", owner_id="u1", model="m1", surface="web", status="idle", updated_at=iso(100)))

        healed = await database.heal_orphaned_running_sessions()
        cleared = await database.clear_deleted_session_goals()
        archived = await database.archive_stale_sessions(reference_time=ref)
        self.assertEqual(healed, 1)
        self.assertEqual(cleared, 1)
        self.assertEqual(archived, 3)

        async with self.sessions() as db:
            self.assertEqual((await db.get(Session, "stuck")).status, "idle")
            self.assertIsNotNone((await db.get(Turn, "t-inc")).finished_at)
            self.assertEqual((await db.get(Session, "busy")).status, "running")
            self.assertEqual((await db.get(Goal, "deleted-sess")).status, "cleared")
            self.assertEqual((await db.get(Goal, "web-active-goal")).status, "active")
            self.assertEqual((await db.get(Goal, "web-fail-goal")).status, "paused")
            for sid in ("auto-fail-old", "web-fail-old", "web-idle-old"):
                self.assertTrue((await db.get(Session, sid)).archived, sid)
            for sid in ("auto-fail-new", "web-active-goal", "web-fail-goal", "web-fail-wait", "web-idle-new", "stuck", "busy"):
                self.assertFalse((await db.get(Session, sid)).archived, sid)

    async def test_reconcile_deleted_automation_completes_even_when_authority_revoked(self):
        from contextlib import asynccontextmanager

        from taskonaut.product_automation_models import ProductAutomationBinding as Binding
        from taskonaut.product_automations import ProductAutomationService

        async with self.engine.begin() as conn:
            await conn.run_sync(Binding.__table__.create)
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            db.add(Binding(
                id="auto-del-1", owner_id="u1", authority_version="v1",
                state="deleted", generation=5,
                source_revision=2, definition_digest="d" * 64,
                schedule_ids="[]", synced_generation=4, sync_state="blocked",
                last_error="Definition or original authority changed.",
                updated_at="2026-12-18T00:00:00+00:00",
            ))

        svc = object.__new__(ProductAutomationService)
        svc.database = self.db
        svc.schema = "taskonaut"
        svc.queue = "taskonaut-native-v1"
        svc.identity = SimpleNamespace(require_current=AsyncMock(side_effect=HTTPException(403, "revoked")))
        svc._writer = AsyncMock()
        svc._pause_remote = AsyncMock()
        svc.connect = AsyncMock(return_value=SimpleNamespace(get_schedule_handle=lambda _id: SimpleNamespace(delete=AsyncMock())))

        @asynccontextmanager
        async def fake_lock(_id):
            yield

        svc._sync_lock = fake_lock
        svc._row = AsyncMock(return_value={
            "id": "auto-del-1", "owner_id": "u1", "paused": True, "revision": 3,
            "definition": json.dumps({
                "harness": "pydantic-v1",
                "triggers": [{"id": "t1", "schedule": {"frequency": "daily", "time": "09:00", "timezone": "UTC"}}],
            }),
        })
        fake_def = SimpleNamespace(
            harness="pydantic-v1",
            triggers=[SimpleNamespace(id="t1", schedule=SimpleNamespace(frequency="daily"))],
        )
        with (
            patch("taskonaut.product_automations._definition", return_value=fake_def),
            patch("taskonaut.product_automations.definition_digest", return_value="other"),
            patch("taskonaut.product_automations.ProductAutomationService._table", lambda _s, n: n),
            patch.object(svc, "_row", svc._row),
        ):
            async def fake_execute(stmt, params=None):
                if "automation_schedules" in str(stmt):
                    return SimpleNamespace(scalars=lambda: [])
                return SimpleNamespace(scalars=lambda: [])

            orig_sessions = self.sessions

            class WrappingSession:
                def __init__(self, inner):
                    self._inner = inner
                async def __aenter__(self):
                    self._s = await self._inner.__aenter__()
                    return self
                async def __aexit__(self, *a):
                    return await self._inner.__aexit__(*a)
                async def execute(self, stmt, params=None):
                    if "automation_schedules" in str(stmt):
                        return SimpleNamespace(scalars=lambda: [])
                    return await self._s.execute(stmt, params)
                async def scalar(self, stmt, params=None):
                    if "automation_runs" in str(stmt):
                        return None
                    return await self._s.scalar(stmt, params)
                def __getattr__(self, name):
                    return getattr(self._s, name)

            class FakeSessions:
                def __call__(self):
                    return WrappingSession(orig_sessions())
                def begin(self):
                    return WrappingSession(orig_sessions.begin())

            svc.database = SimpleNamespace(sessions=FakeSessions(), settings=self.settings)
            result = await svc.reconcile("auto-del-1")
        self.assertEqual(result, {"status": "ready", "generation": 5})
        async with self.sessions() as db:
            b = await db.get(Binding, "auto-del-1")
            self.assertEqual(b.sync_state, "ready")
            self.assertEqual(b.last_error, "")
            self.assertTrue(b.retirement_complete)
            self.assertEqual(b.synced_generation, 5)


if __name__ == "__main__":
    unittest.main()
