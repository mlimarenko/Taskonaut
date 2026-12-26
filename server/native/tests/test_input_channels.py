"""The installation's input channels are settings, not per-sender access."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
from app.config import Settings as AppSettings
from app.connection_authority import save_if_unchanged
from app.connectors import Connectors
from app.schema_initializers import initialize_coordinator_handoff
from app.db import Store
from app.security import Security as AppSecurity
from fastapi import FastAPI, Header, HTTPException
from pydantic import SecretStr

from taskonaut.database import Database
from taskonaut.models import Connection, User
from taskonaut.product_slack import ProductSlack
from taskonaut.settings import Settings
from taskonaut.settings_api import routes


class InputChannelEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Settings.model_construct(database_url="sqlite+aiosqlite:///:memory:"), None)
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            await connection.run_sync(User.__table__.create)
            await connection.run_sync(Connection.__table__.create)
        async with self.sessions.begin() as session:
            session.add(User(
                id="actor", username="actor", display_name="Actor", password="unused",
                preferences=json.dumps({}),
            ))

        async def actor(x_test_actor: str | None = Header(default=None)):
            if x_test_actor != "actor":
                raise HTTPException(401, "Synthetic signed-out actor")
            async with self.sessions() as session:
                return await session.get(User, "actor")

        self.actor = actor

    async def asyncTearDown(self):
        await self.engine.dispose()

    def client(self, runtime, *, raise_app_exceptions=True):
        app = FastAPI()
        app.include_router(routes(runtime, self.actor))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
            base_url="http://synthetic",
        )

    def runtime(self, *, slack_settings=None, product_slack=None):
        return SimpleNamespace(
            database=self.database, product_identity=None,
            settings=slack_settings or Settings.model_construct(product_mode="standalone"),
            product_slack=product_slack,
        )

    async def catalog(self, runtime, headers=None):
        async with self.client(runtime) as client:
            return await client.get("/api/settings/input-channels", headers=headers or {"x-test-actor": "actor"})

    def standalone(self, signing="", team="", bot=""):
        return Settings.model_construct(
            product_mode="standalone", slack_signing_secret=SecretStr(signing),
            slack_team_id=team, slack_bot_token=SecretStr(bot),
        )

    async def test_signed_out_request_is_not_a_catalog(self):
        response = await self.catalog(self.runtime(), headers={"x-test-actor": "nobody"})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("web", response.text)

    async def test_standalone_reports_slack_only_when_handler_and_dispatcher_are_configured(self):
        configured = {"signing": "synthetic", "team": "T00000001", "bot": "synthetic"}
        for slack, expected in (
            ({}, ["web"]),
            ({"signing": "synthetic", "team": "T00000001"}, ["web"]),
            ({"signing": "synthetic", "bot": "synthetic"}, ["web"]),
            (configured, ["web", "slack"]),
        ):
            with self.subTest(slack=slack):
                response = await self.catalog(self.runtime(slack_settings=self.standalone(**slack)))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), expected)

    def product_slack(self, *, ingress):
        directory = Path(self.enterContext(TemporaryDirectory(prefix="input-channels-")))
        settings = AppSettings.model_construct(
            data_dir=directory, public_url="http://localhost",
            slack_bot_enabled=True, slack_session_users="*", slack_signing_secret="synthetic",
        )
        store = Store(directory)
        self.addCleanup(store.close)
        initialize_coordinator_handoff(store)
        security = AppSecurity(settings)
        connectors = Connectors(store, security, settings)
        instance = connectors.create_instance("slack", "Slack")["instance_id"]
        row = connectors.instance(instance)
        save_if_unchanged(
            store, security, instance,
            {"bot": {"access_token": "synthetic", "app_id": "A00000001", "bot_user_id": "U00000001",
                     "team": {"id": "T00000001"}, "scope": "chat:write", "slack_ingress": ingress}},
            row["label"], connectors.connection_revision(instance), expected_generation=row["generation"],
        )
        slack = object.__new__(ProductSlack)
        slack.settings, slack.store, slack.connectors = settings, store, connectors
        slack.product = SimpleNamespace(security=security)
        return slack

    async def test_product_reports_slack_only_from_an_installed_ingress_bot(self):
        for ingress, expected in ((False, ["web"]), (True, ["web", "slack"])):
            with self.subTest(ingress=ingress):
                response = await self.catalog(self.runtime(product_slack=self.product_slack(ingress=ingress)))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), expected)

    async def test_storage_failure_is_not_an_empty_catalog(self):
        slack = self.product_slack(ingress=True)
        slack.store.execute("UPDATE connections SET encrypted=? WHERE provider='slack'", ("not-a-token",))
        async with self.client(self.runtime(product_slack=slack), raise_app_exceptions=False) as client:
            response = await client.get(
                "/api/settings/input-channels", headers={"x-test-actor": "actor"},
            )
        self.assertEqual(response.status_code, 500)
