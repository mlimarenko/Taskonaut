"""Locale preferences use the existing authenticated JSON preference owner."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import ValidationError

from taskonaut.database import Database
from taskonaut.general_preferences import GeneralPreferences, general_preferences
from taskonaut.models import Connection, SessionFolder, User
from taskonaut.settings import Settings
from taskonaut.settings_api import routes


class PreferenceParsingTests(unittest.TestCase):
    def test_existing_preferences_keep_composer_choices_without_locale(self):
        saved = general_preferences(json.dumps({"general": {"delivery_mode": "asap", "connection_ids": ["selected"]}}))
        self.assertEqual(saved, {
            "locale": None, "delivery_mode": "asap", "connection_ids": ["selected"], "hidden_graph_ids": [],
            "quick_action_templates": [], "folder_deliveries": [],
            "session_list": {
                "mode": "folders", "sort": "recent", "time": True, "folder": False,
                "counts": True, "unread_only": False, "order": [],
            },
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

    def test_quick_action_templates_validate_bounds_and_reject_untrimmed_values(self):
        valid = {"label": "Daily", "prompt": "Run the daily check."}
        self.assertEqual(GeneralPreferences(quick_action_templates=[valid]).quick_action_templates[0].model_dump(), valid)
        invalid_values = (
            [{"label": "", "prompt": "Run"}],
            [{"label": " Daily", "prompt": "Run"}],
            [{"label": "Daily", "prompt": "Run "}],
            [{"label": "x" * 81, "prompt": "Run"}],
            [{"label": "Daily", "prompt": "p" * 1001}],
            [{"label": "Daily", "prompt": "Run", "extra": True}],
            [valid] * 101,
            [{"label": "x" * 80, "prompt": "p" * 1000}] * 100,
        )
        for value in invalid_values:
            with self.subTest(value=value[:1]), self.assertRaises(ValidationError):
                GeneralPreferences(quick_action_templates=value)

    def test_session_list_preferences_validate_values_and_order(self):
        valid = {
            "mode": "date", "sort": "manual", "time": False, "folder": True,
            "counts": False, "unread_only": True, "order": ["native:one", "legacy:two"],
        }
        saved = GeneralPreferences(session_list=valid).session_list.model_dump()
        self.assertEqual(saved, valid)
        invalid_values = (
            {**valid, "mode": "manual"},
            {**valid, "sort": "folders"},
            {**valid, "order": ["native:one", "native:one"]},
            {**valid, "order": [""]},
            {**valid, "order": ["x" * 201]},
            {**valid, "order": [f"session-{index}" for index in range(1001)]},
            {**valid, "order": [f"{index:04d}-" + "x" * 195 for index in range(600)]},
            {**valid, "extra": True},
        )
        for value in invalid_values:
            with self.subTest(value=str(value)[:120]), self.assertRaises(ValidationError):
                GeneralPreferences(session_list=value)


class PreferenceEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Settings.model_construct(database_url="sqlite+aiosqlite:///:memory:"), None)
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            await connection.run_sync(User.__table__.create)
            await connection.run_sync(Connection.__table__.create)
            await connection.run_sync(SessionFolder.__table__.create)
        async with self.sessions.begin() as session:
            for identity in ("first", "second"):
                session.add(User(
                    id=identity, username=identity, display_name=identity, password="synthetic-unused",
                    preferences=json.dumps({"unrelated": {"keep": True}, "general": {
                        "delivery_mode": "asap", "connection_ids": ["selected"],
                    }}),
                ))
            await session.flush()
            session.add_all((
                SessionFolder(id="folder-first", user_id="first", name="Project"),
                SessionFolder(id="folder-second", user_id="second", name="Other"),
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
            "quick_action_templates": [], "folder_deliveries": [],
            "session_list": {
                "mode": "folders", "sort": "recent", "time": True, "folder": False,
                "counts": True, "unread_only": False, "order": [],
            },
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

    def folder_delivery(self, folder_id: str = "folder-first", *, deadline: datetime | None = None) -> dict:
        return {
            "folder_id": folder_id, "graph_id": "engineering-piping", "revision": 213,
            "terms": {
                "version": 1, "allowed_targets": ["grant:repo"], "allowed_effects": ["read", "write", "publish"],
                "deadline": (deadline or datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "acceptance_phase": "source",
                "acceptance_policy": {
                    "kind": "delivery", "grant_id": "repo", "project_id": "123", "target_branch": "main",
                    "expected_target_protected": True,
                },
            },
        }

    async def test_folder_deliveries_persist_with_owner_and_deadline_checks(self):
        path = "/api/settings/general"
        headers = {"x-test-actor": "first"}
        profile = self.folder_delivery()
        response = await self.client.patch(path, headers=headers, json={"folder_deliveries": [profile]})
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()["folder_deliveries"]
        self.assertEqual([item["folder_id"] for item in saved], ["folder-first"])
        self.assertEqual((await self.client.get(path, headers=headers)).json()["folder_deliveries"], saved)
        self.assertEqual(
            (await self.client.get(path, headers={"x-test-actor": "second"})).json()["folder_deliveries"], [],
        )
        row = await self.database.user("first")
        self.assertEqual(json.loads(row.preferences)["unrelated"], {"keep": True})

        invalid = (
            [self.folder_delivery("folder-second")],
            [self.folder_delivery(deadline=datetime.now(UTC) - timedelta(minutes=1))],
            [profile, profile],
            [{**profile, "terms": {**profile["terms"], "allowed_targets": ["workspace:session"]}}],
            [{**profile, "folder_id": ""}],
            [profile] * 101,
        )
        for value in invalid:
            with self.subTest(value=value[:1]):
                denied = await self.client.patch(path, headers=headers, json={"folder_deliveries": value})
                self.assertEqual(denied.status_code, 422, denied.text)
        cleared = await self.client.patch(path, headers=headers, json={"folder_deliveries": []})
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["folder_deliveries"], [])

    async def test_invalid_locale_is_rejected_and_null_restores_automatic(self):
        for value in ("RU", "ru-RU", "de", {}, 1):
            response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": value})
            self.assertEqual(response.status_code, 422)
        await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": "ru"})
        response = await self.client.patch("/api/settings/general", headers={"x-test-actor": "first"}, json={"locale": None})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["locale"])

    async def test_quick_action_templates_persist_per_account_through_general_preferences(self):
        path = "/api/settings/general"
        headers = {"x-test-actor": "first"}
        templates = [
            {"label": "Daily", "prompt": "Run the daily check."},
            {"label": "Review", "prompt": "Review the current change."},
        ]
        response = await self.client.patch(path, headers=headers, json={"quick_action_templates": templates})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["quick_action_templates"], templates)
        self.assertEqual(response.json()["connection_ids"], ["selected"])
        self.assertEqual((await self.client.get(path, headers=headers)).json()["quick_action_templates"], templates)
        self.assertEqual(
            (await self.client.get(path, headers={"x-test-actor": "second"})).json()["quick_action_templates"], [],
        )
        row = await self.database.user("first")
        self.assertEqual(json.loads(row.preferences)["unrelated"], {"keep": True})
        response = await self.client.patch(path, headers=headers, json={"locale": "en"})
        self.assertEqual(response.json()["quick_action_templates"], templates)
        invalid_templates = [
            [{"label": "", "prompt": "Run"}],
            [{"label": " Daily", "prompt": "Run"}],
            [{"label": "Daily", "prompt": " "}],
            [{"label": "Daily", "prompt": "p" * 1001}],
            [{"label": "Daily", "prompt": "Run", "extra": True}],
            [templates[0]] * 101,
        ]
        for invalid in invalid_templates:
            with self.subTest(value=invalid[:1]):
                denied = await self.client.patch(path, headers=headers, json={"quick_action_templates": invalid})
                self.assertEqual(denied.status_code, 422)
        cleared = await self.client.patch(path, headers=headers, json={"quick_action_templates": []})
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["quick_action_templates"], [])

    async def test_session_list_preferences_persist_per_account_through_general_preferences(self):
        path = "/api/settings/general"
        headers = {"x-test-actor": "first"}
        preferences = {
            "mode": "none", "sort": "manual", "time": False, "folder": True,
            "counts": False, "unread_only": True, "order": ["native:first", "native:second"],
        }
        response = await self.client.patch(path, headers=headers, json={"session_list": preferences})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session_list"], preferences)
        self.assertEqual(response.json()["connection_ids"], ["selected"])
        self.assertEqual((await self.client.get(path, headers=headers)).json()["session_list"], preferences)
        self.assertEqual(
            (await self.client.get(path, headers={"x-test-actor": "second"})).json()["session_list"],
            {
                "mode": "folders", "sort": "recent", "time": True, "folder": False,
                "counts": True, "unread_only": False, "order": [],
            },
        )
        row = await self.database.user("first")
        self.assertEqual(json.loads(row.preferences)["unrelated"], {"keep": True})
        response = await self.client.patch(path, headers=headers, json={"locale": "en"})
        self.assertEqual(response.json()["session_list"], preferences)
        invalid = (
            {**preferences, "mode": "manual"},
            {**preferences, "sort": "unknown"},
            {**preferences, "order": ["native:first", "native:first"]},
            {**preferences, "order": [""]},
            {**preferences, "order": ["x" * 201]},
            {**preferences, "order": [f"session-{index}" for index in range(1001)]},
            {**preferences, "order": [f"{index:04d}-" + "x" * 195 for index in range(600)]},
            {**preferences, "extra": True},
        )
        for value in invalid:
            with self.subTest(value=str(value)[:120]):
                denied = await self.client.patch(path, headers=headers, json={"session_list": value})
                self.assertEqual(denied.status_code, 422, denied.text)
        cleared = await self.client.patch(path, headers=headers, json={"session_list": {
            "mode": "folders", "sort": "recent", "time": True, "folder": False,
            "counts": True, "unread_only": False, "order": [],
        }})
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["session_list"]["order"], [])
