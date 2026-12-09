"""Saved automations retain their hidden model; new choices may not copy it.

The settings API and the interval runtime are the standalone consumers, and
ProductAutomationService is the product preflight/admission consumer. All three
run through the real graph resolver on the isolated SQLite fixture.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphConfiguration,
)
from taskonaut.api import COOKIE, create_app
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_automation_context_models import ProductAutomationExecutionContext
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_models import ProductAutomationBinding
from taskonaut.product_automations import ProductAutomationService
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings
from taskonaut.settings_models import SettingAutomation
from taskonaut.settings_runtime import admit_automation

CHAT_MODEL = "retained-chat-model"
SUPPORT_MODEL = "retained-support-model"
OTHER_MODEL = "retained-other-model"
MODELS = (CHAT_MODEL, SUPPORT_MODEL, OTHER_MODEL)


def graph(entry_model):
    return AgentGraphDefinition(
        id="saved-model", name="Saved model", entry_node_id="first", allow_entry_override=True,
        nodes=(AgentNode(
            id="first", label="01", outcomes=("done",), selection=ModelSelection(model=entry_model),
            instructions="Handle the saved entry.",
        ),),
        edges=(AgentEdge(id="end", source_node_id="first", on_outcome="done", target_node_id=None),),
    )


def definition(graph_reference, selection):
    return Definition.model_validate({
        "name": "Saved check",
        "prompt": "Run check",
        "triggers": [{"id": "hourly", "schedule": {
            "frequency": "hourly", "time": "09:00", "timezone": "UTC",
        }}],
        "environment_id": "none",
        "graph": graph_reference.model_dump(mode="json"),
        "selection": {"model": selection} if selection else None,
    })


class SavedAutomationModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="saved-automation-model-")
        self.addCleanup(self.directory.cleanup)
        token = Path(self.directory.name) / "runner-token"
        token.write_text("test-runner-token\n")
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=CHAT_MODEL,
            runner_bindings=[], runner_capacity=[], runner_identity_token_file=token,
            model_routes=[
                InferenceRoute(alias=model, model=model, transport="litellm") for model in MODELS
            ],
        ))
        self.addAsyncCleanup(self.runtime.close)
        self.runtime.settings.provision_models(MODELS)
        self.runtime.database.graphs.live_model_routes = None
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
            db.add(user)
            await db.flush()
            cookie, csrf = self.runtime.security.issue_session(user.id, user.auth_version)
            db.add(Session(
                id="session", owner_id="actor", model=CHAT_MODEL,
                visibility="private", surface="web", status="running",
            ))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, run_dispatcher=False)),
            base_url="http://test", cookies={COOKIE: cookie},
            headers={"x-taskonaut-csrf": csrf},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def publish(self, definition):
        async with self.runtime.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await self.runtime.database.graphs.save(definition, 0, actor, transaction=db)
            return await self.runtime.database.graphs.publish(
                definition.id, draft.version, actor, transaction=db,
            )

    def hide_models(self, *hidden):
        self.runtime.settings.model_routes = [
            route.model_copy(update={"selectable": route.alias not in hidden})
            for route in self.runtime.settings.model_routes
        ]
        self.runtime.settings.provision_models(MODELS)

    async def create_automation(self, configuration):
        return await self.client.post("/api/settings/automations", json={
            "name": "Saved check", "prompt": "Run", "session_id": "session",
            "graph_configuration": configuration, "interval_minutes": 5, "paused": True,
        })

    async def test_new_automation_cannot_copy_a_hidden_saved_chat_choice(self):
        publication = await self.publish(graph(SUPPORT_MODEL))
        configuration = {
            "graph": publication.graph.model_dump(mode="json"),
            "selection": {"model": SUPPORT_MODEL, "effort": None},
        }
        self.hide_models(SUPPORT_MODEL)
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()),
        ):
            copied = await self.create_automation(configuration)
        self.assertEqual(copied.status_code, 422, copied.text)
        self.hide_models()
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()),
        ):
            created = await self.create_automation(configuration)
        self.assertEqual(created.status_code, 201, created.text)
        body = created.json()
        self.hide_models(SUPPORT_MODEL, OTHER_MODEL)
        with patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()):
            pause = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": body["revision"],
            })
            self.assertEqual(pause.status_code, 200, pause.text)
            unchanged = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": pause.json()["revision"],
                "graph_configuration": configuration,
            })
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            changed = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": unchanged.json()["revision"],
                "graph_configuration": {
                    "graph": publication.graph.model_dump(mode="json"),
                    "selection": {"model": OTHER_MODEL, "effort": None},
                },
            })
        self.assertEqual(changed.status_code, 422, changed.text)
        async with self.runtime.database.sessions() as db:
            row = await db.get(SettingAutomation, body["id"])
            self.assertEqual((row.model, row.paused), (SUPPORT_MODEL, True))
            self.assertEqual(
                GraphConfiguration.model_validate_json(row.graph_configuration).selection,
                ModelSelection(model=SUPPORT_MODEL),
            )

    async def test_interval_runtime_admits_the_saved_hidden_model(self):
        publication = await self.publish(graph(SUPPORT_MODEL))
        configuration = {
            "graph": publication.graph.model_dump(mode="json"),
            "selection": {"model": SUPPORT_MODEL, "effort": None},
        }
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()),
        ):
            created = await self.create_automation(configuration)
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["id"]
        self.hide_models(SUPPORT_MODEL)
        async with self.runtime.database.sessions.begin() as db:
            row = await db.get(SettingAutomation, identity)
            row.paused, row.state = False, "ready"
        admitted = await admit_automation(self.runtime, identity, "retained-occurrence")
        self.assertEqual(admitted["status"], "admitted", admitted)
        async with self.runtime.database.sessions() as db:
            turn = await db.get(Turn, admitted["turn_id"])
            self.assertEqual(turn.model, SUPPORT_MODEL)

    async def test_product_preflight_and_admission_retain_the_saved_hidden_model(self):
        publication = await self.publish(graph(SUPPORT_MODEL))
        service = ProductAutomationService(
            SimpleNamespace(
                engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                graphs=self.runtime.database.graphs,
                settings=self.runtime.database.settings,
            ),
            SimpleNamespace(schema="test"), SimpleNamespace(), AsyncMock(),
        )
        self.hide_models(SUPPORT_MODEL)
        saved = definition(publication.graph, SUPPORT_MODEL)
        async with self.runtime.database.sessions() as db:
            await service.graph_configuration(db, "actor", saved, selection_source="retained")
            with self.assertRaises(HTTPException) as copied:
                await service.graph_configuration(db, "actor", saved, selection_source="new")
            self.assertEqual(copied.exception.status_code, 422)
            with patch.object(service, "_old_active", AsyncMock(return_value=False)):
                self.assertEqual(await service.blockers(db, {"id": "a" * 32, "owner_id": "actor"}, saved), [])

        binding = SimpleNamespace(
            id="a" * 32, generation=1, owner_id="actor", authority_version="c" * 64,
        )
        fingerprint = service._context_fingerprint(binding.id, 1, "actor", binding.authority_version, [], {})
        async with self.runtime.database.sessions.begin() as db:
            db.add(ProductAutomationBinding(
                id=binding.id, owner_id="actor", authority_version=binding.authority_version,
                source_revision=1, generation=1, state="active", sync_state="ready",
                definition_digest="d" * 64, synced_generation=1,
            ))
            await db.flush()
            db.add(ProductAutomationExecutionContext(
                automation_id=binding.id, generation=1, owner_id="actor",
                authority_version=binding.authority_version, connection_ids="[]",
                workspace_context="{}", fingerprint=fingerprint,
            ))
        async with self.runtime.database.sessions() as db:
            self.assertEqual(await service._execution_context(db, binding, None, saved), ([], {}))


if __name__ == "__main__":  # pragma: no cover - unittest discovery entrypoint
    unittest.main()
