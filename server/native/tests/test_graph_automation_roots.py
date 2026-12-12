"""Automation admission accepts published roots without an inference selection."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    GraphReference,
    WorkspaceCommandSpec,
    WorkspaceNode,
)
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_models import ProductAutomationBinding, ProductAutomationOccurrence
from taskonaut.product_automations import Mutation, ProductAutomationService
from taskonaut.product_identity import ProductGrant
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
from taskonaut.settings_api import routes
from taskonaut.settings_models import SettingAutomation, SettingAutomationRun


def graph(node):
    return AgentGraphDefinition(
        id="schedule", name="Scheduled graph", entry_node_id=node.id, nodes=(node,),
        edges=tuple(AgentEdge(
            id=f"end-{outcome}", source_node_id=node.id, on_outcome=outcome, target_node_id=None,
        ) for outcome in node.outcomes),
    )


def roots():
    return (
        AgentNode(id="agent", label="Agent", selection=ModelSelection(model="selected"), outcomes=("done",)),
        DeterministicNode(
            id="fetch", label="Fetch", operation="gitlab_projects", grant_id="grant", outcomes=("success",),
        ),
        ConditionNode(
            id="check", label="Check", predicate="True", outcomes=("true", "false", "missing", "error"),
        ),
        WorkspaceNode(
            id="workspace", label="Workspace", remote_inference=False,
            workspace=RunnerIdentity(
                runner_id="runner", scope=RunnerScope(actor_id="owner", workspace_key="a" * 64),
                image="runner@sha256:" + "b" * 64, source_sha="c" * 40,
                storage_id="data", helpers_sha256="d" * 64,
            ),
            command=WorkspaceCommandSpec(argv=("/usr/bin/true",), timeout_seconds=10, max_output_bytes=1024),
            outcomes=("success", "failure", "timeout", "output_limit"),
        ),
    )


class AutomationRootTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.actor = User(
            id="owner", username="owner", display_name="Owner", password="unused",
            role="admin", enabled=True, auth_version=1,
        )
        self.session = Session(id="session", owner_id=self.actor.id, visibility="private", surface="web", model="record-only")
        async with self.sessions.begin() as db:
            db.add_all([self.actor, self.session])
        self.resolve = AsyncMock()

        async def available(_db, _reference):
            return SimpleNamespace(definition=self.resolve.return_value[1].model_dump_json())

        self.database = SimpleNamespace(
            sessions=self.sessions,
            user=AsyncMock(return_value=self.actor),
            prefetch_session_audiences=AsyncMock(),
            allowed_session=AsyncMock(return_value=self.session),
            execution_context=AsyncMock(return_value=SimpleNamespace(visibility="private", surface="web")),
            resolve_grants=AsyncMock(return_value=[]),
            graphs=SimpleNamespace(resolve=self.resolve, available=available, executable=available),
            settings=SimpleNamespace(default_model="record-only", temporal_queue="test"),
            engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        )
        self.runtime = SimpleNamespace(
            database=self.database, settings=self.database.settings, product_identity=None,
            security=SimpleNamespace(seal=lambda value: value, unseal=lambda value: value.encode()),
        )

        async def actor():
            return self.actor

        self.app = FastAPI()
        self.app.include_router(routes(self.runtime, actor))
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")
        self.service = ProductAutomationService(
            self.database, SimpleNamespace(schema="test"), SimpleNamespace(), AsyncMock(),
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def _record_manual_admission(self, owner_id="owner"):
        self.automation_id = "a" * 32
        self.manual_key = f"manual:{self.automation_id}:same-request"
        self.recorded_owner = owner_id
        async with self.sessions.begin() as db:
            if owner_id != self.actor.id:
                db.add(User(
                    id=owner_id, username=owner_id, display_name="Previous owner", password="unused",
                    role="user", enabled=True, auth_version=1,
                ))
            db.add(Session(
                id="manual-session", owner_id=owner_id, visibility="private", surface="web", model="record-only",
            ))
            db.add(Turn(
                id="manual-turn", session_id="manual-session", actor_id=owner_id,
                request_key="original-request", request_fingerprint="b" * 64,
                prompt="Original run", model="record-only", status="completed", workflow_id="original-workflow",
            ))
            db.add(ProductAutomationBinding(
                id=self.automation_id, owner_id=owner_id, authority_version="c" * 64,
                source_revision=1, generation=1, state="paused", sync_state="ready",
                definition_digest="d" * 64, synced_generation=1,
            ))
            db.add(ProductAutomationOccurrence(
                occurrence=self.manual_key, automation_id=self.automation_id, generation=1,
                source_revision=1, trigger_id="manual", owner_id=owner_id,
                session_id="manual-session", turn_id="manual-turn", status="admitted",
            ))
        self.service.identity = SimpleNamespace(authorize_admission=AsyncMock(return_value=self.actor))
        self.database.admit_automation = AsyncMock()
        self.enterContext(patch.object(self.service, "_writer", AsyncMock()))
        self.source_row = self.enterContext(patch.object(
            self.service, "_row", AsyncMock(return_value={"owner_id": self.actor.id, "revision": 2}),
        ))
        self.execution_context = self.enterContext(patch.object(self.service, "_execution_context", AsyncMock()))
        return ProductGrant(self.actor.id, "current-authority")

    async def _assert_manual_receipt_unchanged(self):
        self.database.admit_automation.assert_not_awaited()
        self.execution_context.assert_not_awaited()
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(ProductAutomationOccurrence)), 1)
            previous = await db.get(ProductAutomationOccurrence, self.manual_key)
            self.assertEqual((previous.owner_id, previous.source_revision, previous.turn_id),
                             (self.recorded_owner, 1, "manual-turn"))

    async def test_manual_replay_preserves_original_revision_after_definition_changes(self):
        grant = await self._record_manual_admission()
        result = await self.service.run_now(grant, self.automation_id, Mutation(revision=1, request_key="same-request"))
        self.assertEqual(result, {"status": "admitted", "session_id": "manual-session", "turn_id": "manual-turn"})
        await self._assert_manual_receipt_unchanged()

    async def test_manual_replay_rejects_changed_request_revision(self):
        grant = await self._record_manual_admission()
        with self.assertRaises(HTTPException) as caught:
            await self.service.run_now(grant, self.automation_id, Mutation(revision=2, request_key="same-request"))
        self.assertEqual(caught.exception.status_code, 409)
        await self._assert_manual_receipt_unchanged()

    async def test_manual_replay_rejects_previous_owner_receipt(self):
        grant = await self._record_manual_admission(owner_id="previous-owner")
        with self.assertRaises(HTTPException) as caught:
            await self.service.run_now(grant, self.automation_id, Mutation(revision=1, request_key="same-request"))
        self.assertEqual(caught.exception.status_code, 409)
        await self._assert_manual_receipt_unchanged()

    async def test_manual_replay_rechecks_current_caller_authority(self):
        grant = await self._record_manual_admission()
        self.service.identity.authorize_admission.side_effect = HTTPException(403, "Authority revoked.")
        with self.assertRaises(HTTPException) as caught:
            await self.service.run_now(grant, self.automation_id, Mutation(revision=1, request_key="same-request"))
        self.assertEqual(caught.exception.status_code, 403)
        self.source_row.assert_not_awaited()
        await self._assert_manual_receipt_unchanged()

    async def test_archiving_the_selected_chat_blocks_schedule_creation(self):
        async with self.sessions.begin() as db:
            self.session.archived = True
            db.add(self.session)
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()) as reconcile,
        ):
            response = await self.client.post("/api/settings/automations", json={
                "name": "Scheduled check", "prompt": "Run", "session_id": self.session.id,
                "graph_configuration": {"graph": {"id": "schedule", "revision": 1}, "selection": None},
                "interval_minutes": 5,
            })
        self.assertEqual(response.status_code, 409, response.text)
        self.resolve.assert_not_awaited()
        reconcile.assert_not_awaited()

    async def test_settings_create_and_edit_keep_non_agent_graph_configuration(self):
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()),
        ):
            for node in roots():
                with self.subTest(kind=node.kind):
                    resolved = graph(node)
                    self.resolve.return_value = (None, resolved, resolved.entry_node_id)
                    configuration = {"graph": {"id": "schedule", "revision": 1}, "selection": None}
                    created = await self.client.post("/api/settings/automations", json={
                        "name": "Scheduled check", "prompt": "Run", "session_id": "session",
                        "graph_configuration": configuration, "interval_minutes": 5,
                    })
                    self.assertEqual(created.status_code, 201, created.text)
                    body = created.json()
                    expected_model = "selected" if isinstance(node, AgentNode) else "record-only"
                    self.assertEqual(body["model"], expected_model)
                    edited = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                        "paused": True, "expected_revision": body["revision"],
                        "graph_configuration": configuration,
                    })
                    self.assertEqual(edited.status_code, 200, edited.text)
                    async with self.sessions() as db:
                        row = await db.get(SettingAutomation, body["id"])
                        self.assertIsNotNone(row)
                        self.assertEqual(row.model, expected_model)
                        self.assertTrue(row.paused)
                    self.assertEqual(edited.json()["graph_configuration"], configuration)

    async def test_settings_enable_refuses_existing_mode_without_changing_saved_intent(self):
        resolved = graph(roots()[0])
        self.resolve.return_value = (None, resolved, resolved.entry_node_id)
        temporal = SimpleNamespace(create_schedule=AsyncMock(), get_schedule_handle=lambda _: None)
        self.runtime.connect = AsyncMock(return_value=temporal)
        configuration = '{"graph":{"id":"schedule","revision":1},"selection":null}'
        async with self.sessions.begin() as db:
            db.add(SettingAutomation(
                id="saved-schedule", owner_id=self.actor.id, owner_auth_version=self.actor.auth_version,
                session_id=self.session.id, name="Synthetic schedule", prompt="Synthetic instructions",
                model="selected", interval_minutes=5, paused=True, state="ready", revision=3,
                graph_configuration=configuration,
            ))
            await db.flush()
            db.add(SettingAutomationRun(
                id="saved-occurrence", automation_id="saved-schedule", request="Synthetic receipt", status="denied",
            ))

        async def saved_rows():
            async with self.sessions() as db:
                return [
                    (await db.execute(select(model.__table__))).mappings().one()
                    for model in (SettingAutomation, SettingAutomationRun)
                ]

        before = await saved_rows()
        path = "/api/settings/automations/saved-schedule"
        body = {"paused": False, "expected_revision": 3}
        with patch.object(self.runtime, "product_identity", object()):
            denied = await self.client.patch(path, json=body)
        self.assertEqual(denied.status_code, 409, denied.text)
        self.runtime.connect.assert_not_awaited()
        self.assertEqual(await saved_rows(), before)
        self.resolve.assert_not_awaited()

        enabled = await self.client.patch(path, json=body)
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual((enabled.json()["paused"], enabled.json()["revision"], enabled.json()["state"]),
                         (False, 4, "ready"))
        temporal.create_schedule.assert_awaited_once()
        self.assertFalse(temporal.create_schedule.await_args.args[1].state.paused)
        self.assertEqual((await saved_rows())[1], before[1])

    def test_saved_selection_source_requires_the_exact_saved_edit(self):
        def saved(model, revision=1):
            return Definition.model_validate({
                "name": "Saved check",
                "prompt": "Run check",
                "triggers": [{"id": "hourly", "schedule": {
                    "frequency": "hourly", "time": "09:00", "timezone": "UTC",
                }}],
                "graph": {"id": "schedule", "revision": revision},
                "selection": {"model": model},
            })

        current = saved("selected")
        same = saved("selected")
        changed_choice = saved("other")
        changed_graph = saved("selected", revision=2)
        source = ProductAutomationService._selection_source
        self.assertEqual(source("create", same, same), "new")
        self.assertEqual(source("update", same, current), "retained")
        self.assertEqual(source("update", changed_choice, current), "new")
        self.assertEqual(source("update", changed_graph, current), "new")

    async def test_settings_create_requires_a_new_choice_and_unchanged_edit_retains(self):
        resolved = graph(roots()[0])
        self.resolve.return_value = (None, resolved, resolved.entry_node_id)
        configuration = {"graph": {"id": "schedule", "revision": 1}, "selection": {"model": "selected", "effort": None}}
        with (
            patch("taskonaut.settings_api.automation_readiness", AsyncMock(return_value={"create": True})),
            patch("taskonaut.settings_api.reconcile_schedule", AsyncMock()),
        ):
            created = await self.client.post("/api/settings/automations", json={
                "name": "Saved check", "prompt": "Run", "session_id": "session",
                "graph_configuration": configuration, "interval_minutes": 5, "paused": True,
            })
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(self.resolve.await_args.kwargs["selection_source"], "new")
            body = created.json()
            pause = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": body["revision"],
            })
            self.assertEqual(pause.status_code, 200, pause.text)
            self.assertEqual(self.resolve.await_args.kwargs["selection_source"], "retained")
            unchanged = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": pause.json()["revision"],
                "graph_configuration": configuration,
            })
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            self.assertEqual(self.resolve.await_args.kwargs["selection_source"], "retained")
            moved = await self.client.patch(f"/api/settings/automations/{body['id']}", json={
                "paused": True, "expected_revision": unchanged.json()["revision"],
                "graph_configuration": {
                    "graph": {"id": "schedule", "revision": 2},
                    "selection": {"model": "selected", "effort": None},
                },
            })
            self.assertEqual(moved.status_code, 200, moved.text)
            self.assertEqual(self.resolve.await_args.kwargs["selection_source"], "new")

    async def test_product_schedule_validates_non_agent_roots_without_selecting_a_model(self):
        definition = Definition(name="Check", prompt="Run check", graph=GraphReference(id="schedule", revision=1))
        async with self.sessions() as db:
            for node in roots():
                with self.subTest(kind=node.kind):
                    resolved = graph(node)
                    self.resolve.return_value = (None, resolved, resolved.entry_node_id)
                    await self.service.graph_configuration(
                        db, self.actor.id, definition, selection_source="retained",
                    )

    async def test_disabled_product_owner_is_rejected_before_graph_resolution(self):
        async with self.sessions.begin() as db:
            actor = await db.get(User, self.actor.id)
            actor.enabled = False
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as caught:
                await self.service.graph_configuration(
                    db, self.actor.id,
                    Definition(name="Check", prompt="Run check", graph=GraphReference(id="schedule", revision=1)),
                    selection_source="retained",
                )
        self.assertEqual(caught.exception.status_code, 403)
        self.resolve.assert_not_awaited()
