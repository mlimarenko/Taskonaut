"""Synthetic billing reports exercise budget disclosure and personal isolation."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx2 as httpx
import psycopg
from app.broker_ownership import BrokerMaintenance
from app.security import digest
from app.spend import gateway_scope
from app.spend_recovery import RECEIPT_OWNER_PREFIX, receipt_scope_fingerprint
from fastapi import FastAPI, HTTPException
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.analytics import actual_cost
from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_routes import SUBSCRIPTION_GATEWAY_SCOPE
from taskonaut.inference_usage import InferenceUsage
from taskonaut.postgres import create_engine
from taskonaut.product_billing import (
    BillingReader, GatewayKeyScope, IdentityMappings, ObservationLink, SourceRef, broker_recovery_policy,
)
from taskonaut.product_billing_routes import ProductBillingService, routes
from taskonaut.product_inference import (
    INCLUDED_COST_SOURCE,
    INCLUDED_PROVIDER,
    ProductInferenceRequest,
    included_gateway_scope,
    read_standing_budget,
)


class FixtureIdentity:
    def __init__(self):
        self.role = "admin"

    async def authenticate(self, request, *, mutation=False, admin=False):
        if admin and self.role != "admin":
            raise HTTPException(403, "Administrator required.")
        return SimpleNamespace(id="alice", role=self.role, individual=True, grant="grant")

    async def require_current(self, grant):
        return SimpleNamespace(enabled=True, role=self.role)


class BillingBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        source = Path(self.directory.name) / "source.sqlite"
        writer = create_async_engine(f"sqlite+aiosqlite:///{source}")
        timestamp = datetime.now(UTC).isoformat()
        async with writer.begin() as conn:
            for ddl in (
                "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, name TEXT, email TEXT)",
                "CREATE TABLE runs (id TEXT PRIMARY KEY, model TEXT, status TEXT, private_owner_id TEXT)",
                "CREATE TABLE run_roots (run_id TEXT, root_id TEXT)",
                ("CREATE TABLE model_requests (id TEXT PRIMARY KEY, model TEXT, created_at TEXT, status TEXT, "
                 "run_id TEXT, user_id TEXT, cost TEXT)"),
            ):
                await conn.execute(text(ddl))
            for actor, model in (("alice", "alice-model"), ("other-sentinel", "other-secret-model")):
                await conn.execute(text("INSERT INTO users VALUES (:actor, 'oidc', :actor, '')"), {"actor": actor})
                await conn.execute(text("INSERT INTO runs VALUES (:actor, :model, 'completed', '')"),
                                   {"actor": actor, "model": model})
                await conn.execute(text("INSERT INTO run_roots VALUES (:actor, :actor)"), {"actor": actor})
                await conn.execute(text("INSERT INTO model_requests VALUES (:actor, :model, :time, 'completed', "
                                        ":actor, :actor, '0.25')"),
                                   {"actor": actor, "model": model, "time": timestamp})
        await writer.dispose()
        self.source = create_async_engine(f"sqlite+aiosqlite:///file:{source}?mode=ro&uri=true")
        self.native = create_async_engine(f"sqlite+aiosqlite:///{self.directory.name}/native.sqlite")
        async with self.native.begin() as conn:
            await conn.run_sync(InferenceUsage.__table__.create)
            await conn.execute(text("CREATE TABLE taskonaut_sessions (id TEXT, owner_id TEXT, visibility TEXT)"))
            await conn.run_sync(ProductInferenceRequest.__table__.create)
            await conn.execute(ProductInferenceRequest.__table__.insert().values(
                id="ledger", request_key="ledger", logical_key="ledger", session_id="s", turn_id="t",
                actor_id="alice", authority_version="v", model="test", gateway_scope="g", key_hash="k",
                status="failed", created_at=timestamp, owner_pid=1, owner_started=timestamp,
            ))
        self.identity = FixtureIdentity()
        self.policy = InferenceBudget.model_validate({"max_input_tokens": 1024, "request_bytes": 1024,
            "max_cost_usd": "10", "tariffs": [{"alias": "test", "input_usd_per_million": "1",
            "output_usd_per_million": "1"}]})
        self.queries = 0

        def configured_budget():
            self.queries += 1
            return self.policy

        self.service = ProductBillingService(self.identity, self.source, self.native, inference_budget=configured_budget)
        app = FastAPI()
        app.include_router(routes(self.service))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.source.dispose()
        await self.native.dispose()
        self.directory.cleanup()

    async def test_raw_personal_and_admin_report(self):
        personal = await self.service.report(personal=True, viewer_id="alice", include_root_cohorts=True)
        self.assertIsNone(personal["standing_budget"])
        self.assertEqual(self.queries, 0)
        self.assertEqual(personal["root_models"], ["alice-model"])
        self.assertNotIn("other-sentinel", json.dumps(personal))
        self.assertNotIn("other-secret-model", json.dumps(personal))
        organization = await self.service.report(viewer_id="alice", include_root_cohorts=True)
        self.assertEqual(self.queries, 1)
        self.assertEqual(organization["standing_budget"].coverage, "incomplete")
        self.assertIsNone(organization["standing_budget"].remaining_usd)
        self.assertEqual(set(organization["root_models"]), {"alice-model", "other-secret-model"})

    async def test_runtime_constructor_uses_the_same_native_standing_ledger(self):
        settings = SimpleNamespace(
            litellm_api_key="", litellm_api_base="", litellm_spend_recovery_enabled=False,
            litellm_spend_recovery_base="", taskonaut_separate_broker=False,
        )
        runtime = SimpleNamespace(
            product_settings=settings, product_engine=self.source, product_identity=self.identity,
            product_store=None, settings=SimpleNamespace(database_schema=""),
            database=SimpleNamespace(engine=self.native, settings=SimpleNamespace(inference_budget=self.policy)),
        )
        service = ProductBillingService.from_runtime(runtime)
        organization = await service.report(viewer_id="alice")
        personal = await service.report(personal=True, viewer_id="alice")
        async with self.native.connect() as connection:
            expected = await read_standing_budget(connection, self.policy)
        self.assertEqual(organization["standing_budget"], expected)
        self.assertIsNone(personal["standing_budget"])

    async def test_report_does_not_count_an_unpriced_request_as_pending_without_an_origin(self):
        settings = SimpleNamespace(
            litellm_api_key="fixture-key", litellm_api_base="https://generation.example.invalid/v1",
            litellm_spend_recovery_enabled=True, litellm_spend_recovery_base="", taskonaut_separate_broker=False,
        )
        stamp = datetime.now(UTC).isoformat()
        gateway, key_hash = gateway_scope(settings.litellm_api_base), digest(settings.litellm_api_key)
        async with self.native.begin() as conn:
            await conn.execute(ProductInferenceRequest.__table__.update().values(
                gateway_scope=gateway, key_hash=key_hash, next_attempt_at=stamp, status="unknown",
            ))
            await conn.execute(InferenceUsage.__table__.insert().values(
                id="ledger", request_key="ledger", session_id="s", turn_id="t", actor_id="alice",
                model="test", status="interrupted", created_at=stamp, cost_status="missing",
                provider="litellm", provider_scope=gateway,
            ))
        service = ProductBillingService.from_runtime(SimpleNamespace(
            product_settings=settings, product_engine=self.source, product_identity=self.identity,
            product_store=None, settings=SimpleNamespace(database_schema=""),
            database=SimpleNamespace(engine=self.native, settings=SimpleNamespace(inference_budget=None)),
        ))
        report = await service.report(viewer_id="alice")
        self.assertEqual((report["total"]["pending_costs"], report["total"]["missing_costs"]), (0, 1))
        settings.litellm_spend_recovery_base = "https://receipts.example.invalid"
        report = await service.report(viewer_id="alice")
        self.assertEqual((report["total"]["pending_costs"], report["total"]["missing_costs"]), (1, 0))

    async def test_http_personal_admin_denial_and_csv(self):
        with patch("taskonaut.product_billing_routes.read_standing_budget", wraps=read_standing_budget) as query:
            self.identity.role = "member"
            for path in ("/api/settings/billing", "/api/admin/spend"):
                denied = await self.client.get(path)
                self.assertEqual(denied.status_code, 403)
                self.assertNotIn("standing_budget", denied.text)
            self.assertEqual(self.queries, 0)
            query.assert_not_awaited()
            personal = await self.client.get("/api/spend")
            self.assertEqual(personal.status_code, 200, personal.text)
            self.assertIsNone(personal.json()["standing_budget"])
            self.assertNotIn("other-sentinel", personal.text)
            self.assertNotIn("other-secret-model", personal.text)
            self.assertEqual(self.queries, 0)
            query.assert_not_awaited()
            self.identity.role = "admin"
            organization = await self.client.get("/api/settings/billing")
            self.assertEqual(organization.status_code, 200, organization.text)
            self.assertEqual(organization.json()["standing_budget"]["coverage"], "incomplete")
            self.assertEqual(organization.json()["standing_budget"]["cost_basis"], "metered_api")
            self.assertEqual(organization.json()["standing_budget"]["excluded_subscription_requests"], 0)
            self.assertIsNone(organization.json()["standing_budget"]["remaining_usd"])
            query.assert_awaited_once()
            exported = await self.client.get("/api/admin/spend?format=csv&export=users")
            self.assertEqual(exported.status_code, 200, exported.text)
            self.assertIn("other-sentinel", exported.text)

    async def test_subscription_history_remains_in_billing_outside_api_budget(self):
        timestamp = datetime.now(UTC).isoformat()
        async with self.native.begin() as conn:
            await conn.execute(ProductInferenceRequest.__table__.update().values(gateway_scope=SUBSCRIPTION_GATEWAY_SCOPE))
            await conn.execute(InferenceUsage.__table__.insert().values(
                id="ledger", request_key="ledger", session_id="s", turn_id="t", actor_id="alice",
                model="test", provider="openai_subscription", provider_scope=SUBSCRIPTION_GATEWAY_SCOPE,
                created_at=timestamp, status="completed", cost_status="missing",
            ))
        report = await self.service.report(viewer_id="alice")
        self.assertEqual(report["standing_budget"].excluded_subscription_requests, 1)
        self.assertEqual(report["standing_budget"].coverage, "complete")
        self.assertEqual(report["total"]["requests"], 3)
        async with self.native.connect() as conn:
            usage = (await conn.execute(InferenceUsage.__table__.select())).mappings().one()
            self.assertIsNone(usage["cost_usd"])
            self.assertEqual(usage["cost_status"], "missing")

    async def _write_included_pair(self, request_changes=None, usage_changes=None):
        key_hash = "a" * 64
        scope = included_gateway_scope(key_hash)
        timestamp = datetime.now(UTC).isoformat()
        request = {
            "gateway_scope": scope, "key_hash": key_hash, "status": "completed",
            "cost_usd": None, "cost_source": INCLUDED_COST_SOURCE, "reserved_usd": None,
        }
        usage = {
            "provider": INCLUDED_PROVIDER, "provider_scope": scope, "status": "completed",
            "cost_usd": None, "cost_status": "missing", "cost_source": INCLUDED_COST_SOURCE,
            "coverage_error": None, "session_id": "s", "turn_id": "t", "actor_id": "alice",
            "model": "test", "id": "ledger", "request_key": "ledger", "created_at": timestamp,
        }
        request.update(request_changes or {})
        usage.update(usage_changes or {})
        async with self.native.begin() as conn:
            await conn.execute(ProductInferenceRequest.__table__.update().where(
                ProductInferenceRequest.id == "ledger",
            ).values(**request))
            await conn.execute(InferenceUsage.__table__.delete())
            await conn.execute(InferenceUsage.__table__.insert().values(**usage))

    async def _standing(self):
        async with self.native.connect() as conn:
            return await read_standing_budget(conn, self.policy)

    async def test_included_attempt_excludes_only_proven_pair_without_rewriting_missing_cost(self):
        await self._write_included_pair()
        standing = await self._standing()
        self.assertEqual(
            (standing.excluded_subscription_requests, standing.coverage,
             standing.settled_usd, standing.open_reservations_usd, standing.unknown_dispatched_count),
            (1, "complete", Decimal(0), Decimal(0), 0),
        )
        async with self.native.connect() as conn:
            request = (await conn.execute(ProductInferenceRequest.__table__.select())).mappings().one()
            usage = (await conn.execute(InferenceUsage.__table__.select())).mappings().one()
        self.assertIsNone(request["cost_usd"])
        self.assertEqual(request["cost_source"], INCLUDED_COST_SOURCE)
        self.assertIsNone(usage["cost_usd"])
        self.assertEqual(usage["cost_status"], "missing")

    async def test_conflicting_request_zero_and_positive_usage_is_not_hidden(self):
        await self._write_included_pair(
            {"cost_usd": "0", "cost_source": INCLUDED_COST_SOURCE},
            {"cost_usd": "0.25", "cost_status": "actual", "cost_source": INCLUDED_COST_SOURCE},
        )
        standing = await self._standing()
        self.assertEqual(standing.excluded_subscription_requests, 0)
        self.assertEqual(standing.coverage, "complete")
        self.assertEqual(standing.settled_usd, Decimal("0.25"))
        self.assertEqual(standing.committed_usd, Decimal("0.25"))

    async def test_included_proof_failures_remain_unknown_or_charged(self):
        cases = (
            ("metered provider with included source", {}, {"provider": "litellm"}, "incomplete", 1, Decimal(0)),
            (
                "metered missing cost with included source",
                {"gateway_scope": "g"},
                {"provider": "litellm", "provider_scope": "g"}, "incomplete", 1, Decimal(0),
            ),
            (
                "ordinary scope", {"gateway_scope": "g"}, {"provider_scope": "g"},
                "incomplete", 1, Decimal(0),
            ),
            ("missing request source", {"cost_source": None}, {}, "incomplete", 1, Decimal(0)),
            ("missing usage source", {}, {"cost_source": None}, "incomplete", 1, Decimal(0)),
            ("request not completed", {"status": "failed"}, {}, "incomplete", 1, Decimal(0)),
            ("usage not completed", {}, {"status": "failed"}, "incomplete", 1, Decimal(0)),
            ("coverage error", {}, {"coverage_error": "duplicate_provider_receipt"}, "incomplete", 1, Decimal(0)),
            ("missing cost marked actual", {}, {"cost_status": "actual"}, "incomplete", 1, Decimal(0)),
            (
                "positive price cannot be free",
                {"cost_usd": "0.25", "cost_source": INCLUDED_COST_SOURCE},
                {"cost_usd": "0.25", "cost_status": "actual"}, "complete", 0, Decimal("0.25"),
            ),
            (
                "inconsistent zero and missing price",
                {"cost_usd": "0", "cost_source": INCLUDED_COST_SOURCE},
                {"cost_usd": None, "cost_status": "missing"}, "complete", 0, Decimal(0),
            ),
            (
                "positive reservation remains held",
                {"reserved_usd": "0.25"}, {}, "complete", 0, Decimal(0),
            ),
        )
        for label, request_changes, usage_changes, coverage, unknown, settled in cases:
            with self.subTest(case=label):
                await self._write_included_pair(request_changes, usage_changes)
                standing = await self._standing()
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.coverage, coverage)
                self.assertEqual(standing.unknown_dispatched_count, unknown)
                self.assertEqual(standing.settled_usd, settled)
                if label == "positive reservation remains held":
                    self.assertEqual(standing.open_reservations_usd, Decimal("0.25"))
                if label == "positive price cannot be free":
                    self.assertEqual(standing.settled_usd, Decimal("0.25"))
        for field in ("id", "request_key", "session_id", "turn_id", "actor_id", "model", "provider_scope"):
            with self.subTest(case=f"exact join mismatch {field}"):
                await self._write_included_pair(usage_changes={field: "mismatch"})
                standing = await self._standing()
                self.assertEqual(
                    (standing.excluded_subscription_requests, standing.coverage,
                     standing.unknown_dispatched_count),
                    (0, "incomplete", 1),
                )

    async def test_explicit_native_legacy_reconciliation_is_not_double_counted(self):
        timestamp = datetime.now(UTC).isoformat()
        async with self.native.begin() as conn:
            await conn.execute(text("INSERT INTO taskonaut_sessions VALUES ('native-session', 'alice', 'shared')"))
            await conn.execute(InferenceUsage.__table__.insert().values(
                id="native-request", request_key="native-request", model="alice-model", created_at=timestamp,
                status="completed", session_id="native-session", turn_id="turn", actor_id="alice",
                provider_scope="gateway", cost_usd="0.25", cost_status="actual", cost_source="gateway",
            ))
        self.service.mappings = IdentityMappings("fixture", "synthetic", actors={
            SourceRef("native", "alice"): "legacy:alice",
        }, sessions={SourceRef("native", "native-session"): "legacy:alice"})
        self.service.observation_links = (ObservationLink(
            SourceRef("legacy", "alice"), SourceRef("native", "native-request"), "fixture", "v1",
        ),)
        report = await self.service.report(viewer_id="alice")
        self.assertEqual(report["total"]["spend"], "0.50")
        self.assertEqual(report["total"]["requests"], 2)
        self.assertEqual(report["coverage"]["deduplicated_observations"], 1)

    async def test_native_admission_join_and_cross_midnight_counterpart_closure(self):
        # Legacy row falls just before midnight; native row with admission falls just after midnight.
        # Reading only day two must pull the cross-midnight legacy counterpart and attribute
        # the charge to day one (legacy admission clock) without double-counting.
        before = "2026-11-18T23:59:58+00:00"
        after = "2026-11-19T00:00:02+00:00"
        source = Path(self.directory.name) / "source.sqlite"
        writer = create_async_engine(f"sqlite+aiosqlite:///{source}")
        async with writer.begin() as conn:
            await conn.execute(text(
                "INSERT INTO model_requests VALUES ('cross-midnight', 'alice-model', :time, 'completed', 'alice', 'alice', '0.40')"
            ), {"time": before})
        await writer.dispose()
        async with self.native.begin() as conn:
            await conn.execute(text("INSERT INTO taskonaut_sessions VALUES ('cross-s', 'alice', 'shared')"))
            await conn.execute(ProductInferenceRequest.__table__.insert().values(
                id="cross-midnight", request_key="cross-native", logical_key="cross-midnight",
                session_id="cross-s", turn_id="t1", actor_id="alice", authority_version="v",
                model="alice-model", gateway_scope="g", key_hash="k", status="completed",
                created_at=after, owner_pid=1, owner_started=after,
            ))
            await conn.execute(InferenceUsage.__table__.insert().values(
                id="cross-native", request_key="cross-native", model="alice-model", created_at=after,
                status="completed", session_id="cross-s", turn_id="t1", actor_id="alice",
                provider_scope="g", cost_usd="0.40", cost_status="actual", cost_source="gateway",
            ))
            await conn.execute(ProductInferenceRequest.__table__.insert().values(
                id="solo-adm", request_key="solo-native", logical_key="solo-adm",
                session_id="cross-s", turn_id="t2", actor_id="alice", authority_version="v",
                model="alice-model", gateway_scope="g", key_hash="k", status="completed",
                created_at=after, owner_pid=1, owner_started=after,
            ))
            await conn.execute(InferenceUsage.__table__.insert().values(
                id="solo-native", request_key="solo-native", model="alice-model", created_at=after,
                status="completed", session_id="cross-s", turn_id="t2", actor_id="alice",
                provider_scope="g", cost_usd="0.15", cost_status="actual", cost_source="gateway",
                input_tokens=100, output_tokens=50, total_tokens=150,
            ))
        self.service.mappings = IdentityMappings("fixture", "synthetic", actors={
            SourceRef("native", "alice"): "legacy:alice",
        }, sessions={SourceRef("native", "cross-s"): "legacy:alice"})
        self.service.observation_links = (ObservationLink(
            SourceRef("legacy", "cross-midnight"), SourceRef("native", "cross-native"), "fixture", "v1",
        ),)
        day_one = await self.service.report(
            preset="custom", start="2026-11-18T00:00:00Z", end="2026-11-19T00:00:00Z", viewer_id="alice",
        )
        day_two = await self.service.report(
            preset="custom", start="2026-11-19T00:00:00Z", end="2026-11-20T00:00:00Z", viewer_id="alice",
        )
        self.assertEqual(day_one["total"]["spend"], "0.40")
        self.assertEqual(day_one["total"]["requests"], 1)
        self.assertEqual(day_two["total"]["spend"], "0.15")
        self.assertEqual(day_two["total"]["requests"], 1)
        self.assertEqual(day_two["total"]["total_tokens"], 150)

    async def test_blank_provenance_is_not_a_recorded_actual_cost(self):
        self.assertIsNone(actual_cost("0", "actual", " \t"))
        self.assertEqual(str(actual_cost("0", "actual", "gateway")), "0")


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class BrokerRecoveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_maintenance_holder_advertises_its_exact_recovery_scope(self):
        url = os.environ["TASKONAUT_TEST_POSTGRES"]
        schema = "test_receipts_" + uuid4().hex
        engine = create_engine(url)
        self.addAsyncCleanup(engine.dispose)
        own, foreign = GatewayKeyScope("gateway", "own"), GatewayKeyScope("gateway", "foreign")
        label = RECEIPT_OWNER_PREFIX + receipt_scope_fingerprint(own.gateway_scope, own.key_hash)
        started = asyncio.Event()

        def maint(conn, recovery, owner_label):
            database = SimpleNamespace(owner=conn, schema=schema, check_owner=lambda: None)
            return BrokerMaintenance(SimpleNamespace(database=database), recovery, receipt_owner_label=owner_label)

        async def policy():
            async with engine.connect() as conn:
                await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                return await broker_recovery_policy(BillingReader(conn, schema=schema))

        with (
            psycopg.connect(url, autocommit=True) as incumbent,
            psycopg.connect(url, autocommit=True, application_name=label) as replacement,
        ):
            incumbent.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            active = maint(incumbent, SimpleNamespace(start=started.set, close=AsyncMock()), label)
            standby_recovery = SimpleNamespace(start=Mock(), close=AsyncMock())
            standby = maint(replacement, standby_recovery, RECEIPT_OWNER_PREFIX)
            try:
                self.assertFalse((await policy()).matches(own))
                active.start()
                await asyncio.wait_for(started.wait(), timeout=5)
                self.assertFalse(standby.acquire())
                current = await policy()
                self.assertTrue(current.matches(own))
                self.assertFalse(current.matches(foreign))

                await active.close()
                self.assertFalse((await policy()).matches(own))
                self.assertTrue(standby.acquire())
                self.assertFalse((await policy()).matches(own))
                standby_recovery.start.assert_not_called()
            finally:
                await active.close()
                replacement.close()
                incumbent.execute(sql.SQL("DROP SCHEMA {}").format(sql.Identifier(schema)))
