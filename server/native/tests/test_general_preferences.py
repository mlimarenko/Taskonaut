"""Locale preferences use the existing authenticated JSON preference owner."""

import json
import unittest
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import ValidationError

from taskonaut.database import Database
from taskonaut.general_preferences import GeneralPreferences, general_preferences
from taskonaut.models import Connection, User
from taskonaut.settings import Settings
from taskonaut.settings_api import routes


class PreferenceParsingTests(unittest.TestCase):
    def test_existing_preferences_keep_composer_choices_without_locale(self):
        saved = general_preferences(json.dumps({"general": {"delivery_mode": "asap", "connection_ids": ["selected"]}}))
        self.assertEqual(saved, {
            "locale": None, "delivery_mode": "asap", "connection_ids": ["selected"], "hidden_graph_ids": [],
        })

    def test_hidden_graph_ids_are_a_presentation_preference_only(self):
        saved = general_preferences(json.dumps({"general": {"hidden_graph_ids": ["unused-graph"]}}))
        self.assertEqual(saved["hidden_graph_ids"], ["unused-graph"])
        self.assertIsNone(saved["locale"])
        for value in ([""], "unused-graph", [1], ["g" * 201], [f"graph-{index}" for index in range(101)]):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                GeneralPreferences(hidden_graph_ids=value)

    def test_invalid_stored_locale_does_not_discard_other_preferences(self):
        saved = general_preferences(json.dumps({"general": {"locale": "de", "delivery_mode": "asap", "connection_ids": []}}))
        self.assertIsNone(saved["locale"])
        self.assertEqual(saved["delivery_mode"], "asap")
        self.assertEqual(saved["connection_ids"], [])

    def test_request_boundary_accepts_only_supported_literals_or_null(self):
        for value in ("ru", "en", None):
            self.assertEqual(GeneralPreferences(locale=value).locale, value)
        for value in ("ru-RU", "RU", "fr", "", 1, {}, []):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                GeneralPreferences(locale=value)

    def test_broken_stored_document_uses_defaults(self):
        for value in ("not-json", "[]", "null", '{"general": null}'):
            self.assertEqual(general_preferences(value), GeneralPreferences().model_dump())


class PreferenceEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Settings.model_construct(database_url="sqlite+aiosqlite:///:memory:"), None)
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            await connection.run_sync(User.__table__.create)
            await connection.run_sync(Connection.__table__.create)
        async with self.sessions.begin() as session:
            for identity in ("first", "second"):
                session.add(User(
                    id=identity, username=identity, display_name=identity, password="synthetic-unused",
                    preferences=json.dumps({"unrelated": {"keep": True}, "general": {
                        "delivery_mode": "asap", "connection_ids": ["selected"],
                    }}),
                ))

        async def user(identity):
            async with self.sessions() as session:
                return await session.get(User, identity)

        async def actor(x_test_actor: str | None = Header(default=None)):
            found = await user(x_test_actor) if x_test_actor else None
            if found is None:
                raise HTTPException(401, "Synthetic signed-out actor")
            return found

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=self.database, product_identity=None), actor))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def test_locale_patch_preserves_composer_and_unrelated_preferences(self):
        response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": "ru"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "locale": "ru", "delivery_mode": "asap", "connection_ids": ["selected"], "hidden_graph_ids": [],
        })
        row = await self.database.user("first")
        self.assertEqual(json.loads(row.preferences)["unrelated"], {"keep": True})
        response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"delivery_mode": "when_idle"})
        self.assertEqual(response.json()["locale"], "ru")

    async def test_hidden_graph_ids_merge_and_keep_other_accounts_unaffected(self):
        response = await self.client.patch(
            "/api/settings/general", headers={"x-test-actor": "first"}, json={"hidden_graph_ids": ["unused-graph"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["hidden_graph_ids"], ["unused-graph"])
        self.assertEqual(response.json()["connection_ids"], ["selected"])
        row = await self.database.user("first")
        self.assertEqual(json.loads(row.preferences)["unrelated"], {"keep": True})
        read = await self.client.get("/api/settings/general", headers={"x-test-actor": "first"})
        self.assertEqual(read.json()["hidden_graph_ids"], ["unused-graph"])
        other = await self.client.get("/api/settings/general", headers={"x-test-actor": "second"})
        self.assertEqual(other.json()["hidden_graph_ids"], [])
        cleared = await self.client.patch(
            "/api/settings/general", headers={"x-test-actor": "first"}, json={"hidden_graph_ids": []},
        )
        self.assertEqual(cleared.json()["hidden_graph_ids"], [])

    async def test_accounts_and_signed_out_requests_do_not_share_preference_writes(self):
        await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": "en"})
        response = await self.client.get("/api/settings/general", headers={"x-test-actor": "second"})
        self.assertIsNone(response.json()["locale"])
        denied = await self.client.patch("/api/settings/general", json={"locale": "ru"})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(general_preferences((await self.database.user("first")).preferences)["locale"], "en")

    async def test_connection_defaults_persist_only_exact_visible_accounts(self):
        async with self.sessions.begin() as db:
            for account, owner in (("reading", "first"), ("publishing", "first"), ("other-person", "second")):
                db.add(Connection(id=account, name=account, kind="gitlab", credential="", owner_id=owner))
        headers = {"x-test-actor": "first"}
        path = "/api/settings/general"
        chosen = await self.client.patch(path, headers=headers, json={"connection_ids": ["reading"]})
        self.assertEqual(chosen.status_code, 200)
        for invalid in ("gitlab", "other-person"):
            denied = await self.client.patch(path, headers=headers, json={"connection_ids": [invalid]})
            self.assertEqual(denied.status_code, 403)
        saved = await self.client.get(path, headers=headers)
        self.assertEqual(saved.json()["connection_ids"], ["reading"])
        async with self.sessions.begin() as db:
            reading = await db.get(Connection, "reading")
            reading.enabled = False
        both = {"connection_ids": ["reading", "publishing"]}
        retained = await self.client.patch(path, headers=headers, json=both)
        self.assertEqual(retained.json()["connection_ids"], both["connection_ids"])
        removed = await self.client.patch(path, headers=headers, json={"connection_ids": ["publishing"]})
        self.assertEqual(removed.json()["connection_ids"], ["publishing"])
        self.assertEqual((await self.client.patch(path, headers=headers, json=both)).status_code, 403)

    async def test_invalid_locale_is_rejected_and_null_restores_automatic(self):
        for value in ("RU", "ru-RU", "de", {}, 1):
            response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": value})
            self.assertEqual(response.status_code, 422)
        await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": "ru"})
        response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": None})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["locale"])
