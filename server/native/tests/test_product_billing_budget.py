"""Synthetic billing reports exercise budget disclosure and personal isolation."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2 as httpx
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.analytics import actual_cost
from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_routes import SUBSCRIPTION_GATEWAY_SCOPE
from taskonaut.inference_usage import InferenceUsage
from taskonaut.product_billing import IdentityMappings, ObservationLink, SourceRef
from taskonaut.product_billing_routes import ProductBillingService, routes
from taskonaut.product_inference import ProductInferenceRequest, read_standing_budget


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
        settings = SimpleNamespace(litellm_api_key="", litellm_api_base="", litellm_spend_recovery_enabled=False)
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

    async def test_blank_provenance_is_not_a_recorded_actual_cost(self):
        self.assertIsNone(actual_cost("0", "actual", " \t"))
        self.assertEqual(str(actual_cost("0", "actual", "gateway")), "0")
