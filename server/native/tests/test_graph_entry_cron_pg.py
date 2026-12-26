"""The canonical schedule-occurrence handler records its declared first visit.

This is the real ``ProductAutomationService.admit`` activity path against an
isolated PostgreSQL database: the canonical writer lock, the canonical product
identity and ``Database.admit_automation`` all run unmocked. The graph starts
the dialog at ``first`` and the cron declaration at ``cron_step``.
"""

import hashlib
import json
import os
import secrets
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import psycopg
import test_automation_youtrack_events as youtrack
from app.automation_definitions import Timing
from app.automation_sources import EventTrigger
from app.config import Settings as ProductSettings
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphEntry,
    GraphParameter,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDefault,
    AgentGraphPublication,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.contracts import Grant, RunScope
from taskonaut.database import Database
from taskonaut.inference_acceptance import InferenceAcceptance
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_auth import register_local, seed_local_admin
from taskonaut.product_automation_context_models import (
    ProductAutomationExecutionContext as ExecutionContext,
)
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import PENDING, ProductAutomationEvents
from taskonaut.product_automation_events import routes as event_routes
from taskonaut.product_automation_models import ProductAutomationBinding as Binding
from taskonaut.product_automation_models import ProductAutomationOccurrence as Occurrence
from taskonaut.product_automations import ProductAutomationService, definition_digest
from taskonaut.product_automations import routes as automation_routes
from taskonaut.product_config import CORE_IDENTITY
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.security import Security, password_hash
from taskonaut.settings import Settings

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
CHAT_MODEL = "cron-chat-model"
CRON_MODEL = "cron-step-model"
LOCAL_PASSWORD = "synthetic-local-password"
SUPPORT = "0b3f1c52-6f1d-4f0a-9d4e-2a1a7c5e8d90"
OTHER = "1c4e2d63-7a2e-4f1b-8e5f-3b2b8d6f9ea1"
SLACK_EVENT = EventTrigger.model_validate({
    "provider": "slack", "event": "message.posted", "channel_id": "C1234567890",
})
TIMING = Timing.model_validate({"frequency": "cron", "cron": "0 9 * * 1-5", "timezone": "UTC"})


def event_graph():
    first, support = (
        AgentNode(id="first", label="01", outcomes=("done",), selection=ModelSelection(model=CHAT_MODEL),
                  instructions="Dialog step."),
        AgentNode(id="support", label="03", outcomes=("done",), selection=ModelSelection(model=CRON_MODEL),
                  instructions="Verified event step."),
    )
    return AgentGraphDefinition(
        id="event-ingress", name="Event ingress", entry_node_id="first",
        allow_entry_override=True,
        entries=(GraphEntry.model_validate({
            "id": "support", "kind": "event", "target_node_id": "support",
            "connection_id": SUPPORT, "event": SLACK_EVENT.model_dump(mode="json"),
        }),),
        nodes=(first, support),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id=None),
            AgentEdge(id="support-done", source_node_id="support", on_outcome="done", target_node_id=None),
        ),
    )


class EventSettings:
    """Product settings for the Slack event path; the rest stays the native one."""

    slack_signing_secret = SecretStr("slack-signing-secret")
    slack_bot_enabled = True
    slack_session_users = "*"

    def __init__(self, native):
        self._native = native

    def __getattr__(self, name):
        return getattr(self._native, name)


class SlackBoundary:
    """The only synthesized boundary: the exact installation behind a grant.

    The signed Slack envelope is replaced by the caller-supplied verified
    ``authority``; every event, authority, entry and admission decision below
    runs in the real server code.
    """

    def __init__(self):
        self.grants = {
            identity: Grant(
                id=identity, kind="slack", revision=1, credential="sealed", read_only=False,
                policy={"product": {"personal_owner": None, "access": "organization"}},
            )
            for identity in (SUPPORT, OTHER)
        }

    async def resolve_grants(self, actor_id, selections, *, shared_session=False, surface="web", db=None):
        return [self.grants[identity] for identity in selections]

    async def slack_installation_for_grant(self, grant, *, db=None):
        return {"team_id": "T1", "authority": "app-support" if grant.id == SUPPORT else "app-other"}


def historical_graph():
    first, second = (
        AgentNode(id="first", label="01", outcomes=("done",), selection=ModelSelection(model=CHAT_MODEL),
                  instructions="Dialog step."),
        AgentNode(id="second", label="02", outcomes=("done",), selection=ModelSelection(model=CHAT_MODEL),
                  instructions="Second step."),
    )
    return AgentGraphDefinition(
        id="historical", name="Historical", entry_node_id="first", allow_entry_override=True,
        nodes=(first, second),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"),
            AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
        ),
    )


def graph():
    first, cron = (
        AgentNode(id="first", label="01", outcomes=("done",), selection=ModelSelection(model=CHAT_MODEL),
                  instructions="Dialog step."),
        AgentNode(id="cron_step", label="03", outcomes=("done",), selection=ModelSelection(model=CRON_MODEL),
                  instructions="Cron step."),
    )
    return AgentGraphDefinition(
        id="cron-ingress", name="Cron ingress", entry_node_id="first",
        allow_entry_override=True,
        entries=(GraphEntry.model_validate({
            "id": "cron", "kind": "schedule", "target_node_id": "cron_step", "schedule": TIMING,
        }),),
        parameters=(GraphParameter(key="interactive", label="Ask questions", type="boolean", default=True),),
        nodes=(first, cron),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id=None),
            AgentEdge(id="cron-done", source_node_id="cron_step", on_outcome="done", target_node_id=None),
        ),
    )


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class CanonicalCronIngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        suffix = uuid4().hex[:8]
        self.product = f"taskonaut_cron_{suffix}"
        self.native = f"{self.product}_native"
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native):
                admin.execute(f'CREATE SCHEMA "{schema}"')
            admin.execute(
                f'CREATE TABLE "{self.product}".users (id text PRIMARY KEY, kind text NOT NULL, '
                "email text NOT NULL DEFAULT '', name text NOT NULL, linked_user_id text, "
                "created_at text NOT NULL, updated_at text NOT NULL)"
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".authentication_policy '
                "(id integer PRIMARY KEY, login_policy text NOT NULL, revision integer NOT NULL, "
                "updated_by text NOT NULL, updated_at text NOT NULL)"
            )
            admin.execute(f'INSERT INTO "{self.product}".authentication_policy '
                          "VALUES (1, 'both', 1, 'bootstrap', 'then')")
            # Canonical source tables read through the unchanged product schema.
            admin.execute(
                f'CREATE TABLE "{self.product}".automations '
                "(id text PRIMARY KEY, owner_id text NOT NULL, revision integer NOT NULL, "
                "paused integer NOT NULL, definition text NOT NULL, "
                "synced_revision integer NOT NULL DEFAULT 0, synced_schedule_version integer NOT NULL DEFAULT 0, "
                "sync_error text NOT NULL DEFAULT '', created_at text NOT NULL DEFAULT '', "
                "updated_at text NOT NULL DEFAULT '')"
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".automation_runs '
                "(occurrence text PRIMARY KEY, automation_id text, revision integer, run_id text, "
                "outcome text, detail text, created_at text)"
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".automation_events '
                "(occurrence text PRIMARY KEY, automation_id text, revision integer, context text, "
                "status text, detail text, received_at text, expires_at text)"
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".automation_webhooks '
                "(automation_id text, provider text, encrypted text, PRIMARY KEY (automation_id, provider))"
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".run_ancestry (ancestor_id text, run_id text)'
            )
            admin.execute(
                f'CREATE TABLE "{self.product}".runs (id text PRIMARY KEY, status text, '
                "private_owner_id text, deleted_at text, deletion_requested_at text)"
            )
        self.addCleanup(self.drop)

        self.directory = tempfile.TemporaryDirectory(prefix="graph-cron-pg-")
        self.addCleanup(self.directory.cleanup)
        from taskonaut.settings import _operating_candidate

        # A fixture operating state: no installation.json, no budget grant.
        with _operating_candidate.set({}):
            self.native_settings = Settings(
                _env_file=None, data_dir=Path(self.directory.name),
                database_url=POSTGRES, product_mode="existing",
                database_schema=self.native, native_schema_mode="verify",
                default_model=CRON_MODEL,
                inference_acceptance=InferenceAcceptance.model_validate({
                    "id": str(uuid4()), "selection": {"model": CRON_MODEL, "effort": None},
                    "deployment_id": str(uuid4()),
                    "started_at": datetime.now(UTC),
                    "expires_at": datetime.now(UTC) + timedelta(hours=1),
                    "request_limit": 10, "output_limit": 64, "request_bytes": 4096,
                    "max_input_tokens": 65536,
                    "input_usd_per_million": "1", "output_usd_per_million": "2",
                    "max_cost_usd": "1",
                }),
                model_routes=[
                    InferenceRoute(alias=model, model=model, transport="litellm")
                    for model in (
                        CHAT_MODEL, CRON_MODEL,
                        "dialog-step-model", "support-step-model", "billing-step-model",
                    )
                ],
            )
        self.native_settings.provision_models((
            CHAT_MODEL, CRON_MODEL, "dialog-step-model", "support-step-model", "billing-step-model",
        ))
        self.database = Database(self.native_settings, Security(Fernet.generate_key()))
        self.database.graphs.live_model_routes = None
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.sessions.begin() as db:
            self.owner = await seed_local_admin(db, self.product, "admin", LOCAL_PASSWORD)

        product_settings = ProductSettings(
            _env_file=None, public_url="http://localhost",
            taskonaut_database_url=POSTGRES, taskonaut_database_schema=self.product,
            taskonaut_native_schema=self.native, taskonaut_schema_mode="verify",
            session_secret="s" * 32, encryption_key=Fernet.generate_key().decode(),
        )
        self.source_engine = create_async_engine(
            "postgresql+asyncpg://" + POSTGRES.split("://", 1)[1],
        )
        self.addAsyncCleanup(self.source_engine.dispose)
        self.identity = ProductIdentityAdapter(
            product_settings, self.source_engine, schema=self.product,
            native_engine=self.database.engine,
        )
        self.principal = await self.identity.current(self.owner)
        self.database.product_identity = self.identity
        self.service = ProductAutomationService(
            self.database, self.identity, self.native_settings, AsyncMock(), workspace=None,
        )
        self.definition = Definition.model_validate({
            "name": "Cron check", "prompt": "Run the cron entry.",
            "triggers": [{"id": "cron", "schedule": TIMING.model_dump(mode="json")}],
            "graph": {"id": "cron-ingress", "revision": 1},
            "connection_ids": [], "harness": CORE_IDENTITY,
            "parameters": {"interactive": False},
        })
        self.automation = "a" * 32
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(graph().id, draft.version, actor, transaction=db)
            db.add(Binding(
                id=self.automation, owner_id=self.owner,
                authority_version=self.principal.authority_version, source_revision=1,
                generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(self.definition), synced_generation=1,
            ))
            await db.flush()
            db.add(ExecutionContext(
                automation_id=self.automation, generation=1, owner_id=self.owner,
                authority_version=self.principal.authority_version,
                connection_ids="[]", workspace_context="{}",
                fingerprint=ProductAutomationService._context_fingerprint(
                    self.automation, 1, self.owner, self.principal.authority_version, [], {},
                ),
            ))
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(
                f'INSERT INTO "{self.product}".automations (id,owner_id,revision,paused,definition) '
                "VALUES (%s,%s,1,1,%s)",
                (self.automation, self.owner, self.definition.model_dump_json()),
            )

    def drop(self):
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native):
                admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    async def add_local_user(self, login: str, role: str) -> str:
        async with self.database.sessions.begin() as db:
            row = User(
                username=login, display_name=login.title(), password=password_hash(LOCAL_PASSWORD),
                role=role, enabled=True, auth_version=1,
            )
            await register_local(db, self.product, row)
            return row.id

    def occurrence(self, at: datetime):
        return f"native:{self.automation}:cron:{at.astimezone(UTC).isoformat()}"

    @staticmethod
    def configuration(graph_id, triggers, selection=None, session_id=None):
        payload = {
            "name": "Configuration check", "prompt": "Run the source.",
            "triggers": triggers, "graph": {"id": graph_id, "revision": 1},
            "connection_ids": [], "harness": CORE_IDENTITY,
        }
        if selection is not None:
            payload["selection"] = selection
        if session_id is not None:
            payload["session_id"] = session_id
        return Definition.model_validate(payload)

    async def assert_nothing_recorded(self, call):
        async with self.database.sessions() as db:
            turns = await db.scalar(select(func.count()).select_from(Turn))
            snapshots = await db.scalar(select(func.count()).select_from(ExecutionContext))
        with self.assertRaises(HTTPException) as refused:
            await call()
        self.assertEqual(refused.exception.status_code, 422)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), turns)
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(ExecutionContext)), snapshots,
            )

    async def test_a_declared_schedule_refuses_the_dialog_override_before_a_snapshot(self):
        override = {"model": CHAT_MODEL, "effort": None}
        definition = self.configuration(
            "cron-ingress", [{"id": "cron", "schedule": TIMING.model_dump(mode="json")}], override,
        )
        # The dialog-shaped resolve would accept it; the real schedule source
        # must refuse before a configuration snapshot can be saved or activated.
        await self.assert_nothing_recorded(
            lambda: self._configuration_call(definition),
        )
        async with self.database.sessions() as db:
            blockers = await self.service.blockers(
                db, {"id": "c" * 32, "owner_id": self.owner, "revision": 1}, definition,
            )
        self.assertIn("published_graph_requires_explicit_owner_configuration", blockers)
        accepted = self.configuration(
            "cron-ingress", [{"id": "cron", "schedule": TIMING.model_dump(mode="json")}],
        )
        await self._configuration_call(accepted)

    async def test_a_stale_stored_dialog_override_never_blocks_an_external_configuration(self):
        session_id = "11111111-1111-4111-8111-111111111111"
        schedule = [{"id": "cron", "schedule": TIMING.model_dump(mode="json")}]
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(
                id="session:" + session_id, graph_id="cron-ingress", revision=1,
                selection=ModelSelection(model="removed-model").model_dump_json(),
            ))
        # selection=None with a stale saved dialog model still configures the
        # declared schedule: the external resolver never reads it.
        await self._configuration_call(self.configuration(
            "cron-ingress", schedule, session_id=session_id,
        ))
        # An explicit external override is still refused.
        await self.assert_nothing_recorded(lambda: self._configuration_call(self.configuration(
            "cron-ingress", schedule, {"model": CHAT_MODEL, "effort": None}, session_id=session_id,
        )))
        # The historical path keeps applying its saved dialog model.
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(historical_graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(historical_graph().id, draft.version, actor, transaction=db)
            stored = await db.get(AgentGraphDefault, "session:" + session_id)
            stored.graph_id, stored.revision = "historical", 1
            stored.selection = ModelSelection(model=CHAT_MODEL).model_dump_json()
        await self._configuration_call(self.configuration(
            "historical", schedule, session_id=session_id,
        ))

    async def test_a_declared_event_refuses_the_dialog_override_before_a_snapshot(self):
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(event_graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(event_graph().id, draft.version, actor, transaction=db)
        trigger = {"id": "mention", "event": SLACK_EVENT.model_dump(mode="json")}
        override = {"model": CHAT_MODEL, "effort": None}
        refused = self.configuration("event-ingress", [trigger], override)
        await self.assert_nothing_recorded(lambda: self._configuration_call(refused))
        async with self.database.sessions() as db:
            blockers = await self.service.blockers(
                db, {"id": "c" * 32, "owner_id": self.owner, "revision": 1}, refused,
            )
        self.assertIn("published_graph_requires_explicit_owner_configuration", blockers)
        await self._configuration_call(self.configuration("event-ingress", [trigger]))

    async def test_a_historical_graph_without_entries_keeps_the_dialog_override(self):
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(historical_graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(historical_graph().id, draft.version, actor, transaction=db)
        definition = self.configuration(
            "historical",
            [{"id": "cron", "schedule": TIMING.model_dump(mode="json")}],
            {"model": CHAT_MODEL, "effort": None},
        )
        await self._configuration_call(definition)

    async def _configuration_call(self, definition):
        async with self.database.sessions() as db:
            await self.service.graph_configuration(db, self.owner, definition, selection_source="new")

    async def test_launch_fields_and_paused_automation_round_trip(self):
        manifest = graph().model_dump(mode="json")
        manifest["id"] = "launch-fields"
        manifest["parameters"] = [
            {"key": "interactive", "label": "Ask questions", "type": "boolean", "required": True},
            {"key": "count", "label": "Count", "type": "integer", "required": True},
            {"key": "other", "label": "Other", "type": "integer", "required": True},
        ]
        manifest["nodes"][1]["inputs"] = {"count": {"kind": "input", "key": "count"}}
        event_node = manifest["nodes"][1] | {
            "id": "event_step", "label": "04",
            "inputs": {"other": {"kind": "input", "key": "other"}},
        }
        manifest["nodes"].append(event_node)
        manifest["edges"].append({
            "id": "event-done", "source_node_id": "event_step",
            "on_outcome": "done", "target_node_id": None,
        })
        manifest["entries"].append({
            "id": "support", "kind": "event", "target_node_id": "event_step",
            "connection_id": SUPPORT, "event": SLACK_EVENT.model_dump(mode="json"),
        })
        definition = AgentGraphDefinition.model_validate(manifest)
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(definition, 0, actor, transaction=db)
            await self.database.graphs.publish(definition.id, draft.version, actor, transaction=db)
        application = FastAPI()
        application.include_router(automation_routes(self.service))
        security = self.identity.legacy_security
        sid = "launch-fields-test"
        cookie = security.signer.dumps({
            "sid": sid, "role": "admin", "method": "password",
            "user_id": self.owner, "auth_version": 1,
        })
        headers = {"origin": "http://localhost", "x-csrf-token": security.csrf(sid)}
        member_id = await self.add_local_user("member", "member")
        schedule = {"id": "cron", "schedule": TIMING.model_dump(mode="json")}
        event = {"id": "event", "event": SLACK_EVENT.model_dump(mode="json")}
        query = {"graph": {"id": definition.id, "revision": 1}, "triggers": [schedule]}
        saved = {
            "name": "Launch fields", "prompt": "Run the scheduled step.",
            "graph": query["graph"], "triggers": [schedule], "harness": CORE_IDENTITY,
            "connection_ids": [],
        }

        def counts():
            with psycopg.connect(POSTGRES) as db:
                return tuple(db.execute(f'SELECT count(*) FROM "{schema}"."{table}"').fetchone()[0]
                             for schema, table in (
                                 (self.product, "automations"), (self.product, "automation_runs"),
                                 (self.native, "taskonaut_turns"),
                                 (self.native, "taskonaut_product_automation_operations"),
                                 (self.native, "taskonaut_agent_graph_runs"),
                                 (self.native, "taskonaut_agent_graph_visits"),
                                 (self.native, "taskonaut_agent_graph_invocations"),
                             ))

        legacy_sid = "legacy-shared-fields-test"
        legacy_cookie = security.signer.dumps({"sid": legacy_sid, "role": "admin", "method": "password"})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost",
            cookies={"workspace_session": legacy_cookie},
            headers={"origin": "http://localhost", "x-csrf-token": security.csrf(legacy_sid)},
        ) as legacy_client:
            refused = await legacy_client.post("/api/product/automations/launch-fields", json=query)
            self.assertEqual(refused.status_code, 401, refused.text)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost",
            cookies={"workspace_session": cookie}, headers=headers,
        ) as client:
            before = counts()
            denied = await client.post("/api/product/automations/launch-fields", json=query, headers={"x-csrf-token": ""})
            self.assertEqual(denied.status_code, 403, denied.text)
            preview = await client.post("/api/product/automations/launch-fields", json=query)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual({field["key"] for field in preview.json()["fields"]}, {"interactive", "count"})
            self.assertEqual(preview.json()["incompatible"], [])
            mixed = await client.post("/api/product/automations/launch-fields", json=query | {"triggers": [schedule, event]})
            self.assertEqual(mixed.status_code, 200, mixed.text)
            self.assertEqual(set(mixed.json()["incompatible"]), {"Count", "Other"})
            self.assertEqual(counts(), before)
            missing = await client.post("/api/product/automations", json={
                "revision": 0, "request_key": "missing-parameters", "definition": saved,
            })
            self.assertEqual(missing.status_code, 422, missing.text)
            self.assertEqual(counts(), before)
            saved["parameters"] = {"interactive": False, "count": 0}
            created = await client.post("/api/product/automations", json={
                "revision": 0, "request_key": "create-automation", "definition": saved,
            })
            self.assertEqual(created.status_code, 200, created.text)
            identity = created.json()["id"]
            after_create = counts()
            reopened = await client.get(f"/api/product/automations/{identity}/preview")
            self.assertEqual(reopened.status_code, 200, reopened.text)
            self.assertEqual(reopened.json()["definition"]["parameters"], saved["parameters"])
            self.assertTrue(reopened.json()["legacy_paused"])
            self.assertEqual(counts(), after_create)
            saved["parameters"] = {"interactive": False, "count": 2}
            updated = await client.put(f"/api/product/automations/{identity}", json={
                "revision": created.json()["revision"], "request_key": "update-automation", "definition": saved,
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            reopened = await client.get(f"/api/product/automations/{identity}/preview")
            self.assertEqual(reopened.json()["definition"]["parameters"], saved["parameters"])
            self.assertTrue(reopened.json()["legacy_paused"])
            async with self.database.sessions.begin() as db:
                publication = await db.get(AgentGraphPublication, definition.id)
                publication.listed = False
            retained = await client.post("/api/product/automations/launch-fields", json=query | {"identity": identity})
            self.assertEqual(retained.status_code, 200, retained.text)
            member_sid = "nonowner-fields-test"
            member_cookie = security.signer.dumps({
                "sid": member_sid, "role": "member", "method": "password",
                "user_id": member_id, "auth_version": 1,
            })
            nonowner = await client.post("/api/product/automations/launch-fields", json=query | {"identity": identity}, headers={
                "cookie": f"workspace_session={member_cookie}",
                "x-csrf-token": security.csrf(member_sid),
            })
            self.assertEqual(nonowner.status_code, 403, nonowner.text)
            self.assertNotIn("fields", nonowner.json())
            new = await client.post("/api/product/automations/launch-fields", json=query)
            self.assertEqual(new.status_code, 422, new.text)
            forged = await client.post("/api/product/automations/launch-fields", json=query | {"identity": self.automation})
            self.assertEqual(forged.status_code, 422, forged.text)
            retained_update = await client.put(f"/api/product/automations/{identity}", json={
                "revision": updated.json()["revision"], "request_key": "retained-automation", "definition": saved,
            })
            self.assertEqual(retained_update.status_code, 200, retained_update.text)
            reopened = await client.get(f"/api/product/automations/{identity}/preview")
            self.assertEqual(reopened.status_code, 200, reopened.text)
            self.assertEqual(reopened.json()["definition"]["parameters"], saved["parameters"])
            self.assertTrue(reopened.json()["legacy_paused"])
            final = counts()
            self.assertEqual(final[1:3], before[1:3])
            self.assertEqual(final[4:], before[4:])
        self.service.connect.assert_not_awaited()

    async def test_owner_retires_a_paused_definition_without_scheduling_and_retains_history(self):
        member_id = await self.add_local_user("member", "member")
        application = FastAPI()
        application.include_router(automation_routes(self.service))
        security = self.identity.legacy_security
        accounts = {"admin": (self.owner, "admin"), "member": (member_id, "member")}

        def signed_headers(role):
            sid = f"{role}-retirement-test"
            user_id, claimed_role = accounts[role]
            claims = {
                "sid": sid, "role": claimed_role, "method": "password",
                "user_id": user_id, "auth_version": 1,
            }
            return {
                "cookie": f"workspace_session={security.signer.dumps(claims)}",
                "origin": "http://localhost", "x-csrf-token": security.csrf(sid),
            }

        def saved_source(identity):
            with psycopg.connect(POSTGRES) as db:
                return db.execute(
                    f'SELECT definition,revision,paused,synced_revision,synced_schedule_version '
                    f'FROM "{self.product}".automations WHERE id=%s', (identity,),
                ).fetchone()

        definition = self.definition.model_dump(mode="json") | {
            "name": "Paused retirement", "environment_id": "none", "harness": Definition.model_fields["harness"].default,
        }
        root = "/api/product/automations"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost", headers=signed_headers("admin"),
        ) as client:
            created = await client.post(root, json={
                "revision": 0, "request_key": "create-paused", "definition": definition,
            })
            self.assertEqual(created.status_code, 200, created.text)
            identity = created.json()["id"]
            path = f"{root}/{identity}"
            before = saved_source(identity)
            with psycopg.connect(POSTGRES, autocommit=True) as db:
                db.execute(
                    f'INSERT INTO "{self.product}".automation_runs VALUES (%s,%s,1,NULL,%s,%s,%s)',
                    ("recorded-occurrence", identity, "completed", "Historical receipt", "2026-01-01T00:00:00+00:00"),
                )
                db.execute(f'UPDATE "{self.product}".automations SET paused=0 WHERE id=%s', (identity,))
            history = await client.get(f"{path}/history")
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual([item["occurrence"] for item in history.json()["history"]], ["recorded-occurrence"])
            body = {"revision": before[1], "request_key": "retire-paused"}
            working = (await client.get(path + "/preview")).json()
            self.assertIsNone(working["native"])
            self.assertFalse(working["capabilities"]["retire"])
            self.assertEqual((await client.post(path + "/retire", json=body)).status_code, 409)
            self.assertEqual(saved_source(identity), (before[0], before[1], 0, *before[3:]))
            with psycopg.connect(POSTGRES, autocommit=True) as db:
                db.execute(f'UPDATE "{self.product}".automations SET paused=1 WHERE id=%s', (identity,))
            paused = (await client.get(path + "/preview")).json()
            self.assertTrue(paused["capabilities"]["retire"])
            for overrides, headers, status in (
                ({}, signed_headers("member"), 403),
                ({}, {"x-csrf-token": ""}, 403),
                ({"revision": body["revision"] + 1}, {}, 409),
            ):
                refused = await client.post(path + "/retire", json=body | overrides, headers=headers)
                self.assertEqual(refused.status_code, status, refused.text)
            self.assertEqual(saved_source(identity), before)
            async with self.database.sessions() as db:
                self.assertIsNone(await db.get(Binding, identity))

            retired = await client.post(path + "/retire", json=body)
            self.assertEqual(retired.status_code, 200, retired.text)
            revision = before[1] + 1
            result = retired.json()
            self.assertEqual((result["revision"], result["native_state"], result["sync_state"]), (revision, "deleted", "ready"))
            replay = await client.post(path + "/retire", json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json(), result)
            self.assertEqual(saved_source(identity), (before[0], revision, *before[2:]))
            self.assertEqual((await client.get(path + "/history")).json(), history.json())
            preview = (await client.get(path + "/preview")).json()
            self.assertEqual(preview["definition"], paused["definition"])
            self.assertEqual(preview["schedule"]["admission"], "fenced_retired")
            self.assertIsNone(preview["schedule"]["next_fire"])
            self.assertFalse(any(preview["capabilities"][action] for action in ("enable", "run", "retire")))
            for step in ("enable", "run"):
                refused = await client.post(path + "/" + step, json={"revision": revision, "request_key": f"refused-{step}"})
                self.assertEqual(refused.status_code, 409, refused.text)
            page = (await client.get(root, params={"limit": 1})).json()
            self.assertEqual([row["id"] for row in page["automations"]], [self.automation])
            self.assertIsNone(page["next_offset"])
            for state in ("all", "unmigrated", "paused", "active", "blocked", "retired"):
                page = await client.get(root, params={"state": state, "q": " PAUSED RETIREMENT "})
                self.assertEqual(page.status_code, 200, page.text)
                self.assertEqual(
                    [row["id"] for row in page.json()["automations"]], [identity] if state == "retired" else [],
                )

        async with self.database.sessions() as db:
            binding = await db.get(Binding, identity)
            self.assertTrue(binding.retirement_complete)
            self.assertEqual(binding.source_revision, revision)
            self.assertEqual(await db.scalar(select(func.count()).select_from(ExecutionContext).where(
                ExecutionContext.automation_id == identity,
            )), 0)
            for model in (Turn, AgentGraphRun, AgentGraphVisit):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)
        self.assertEqual(await self.service.dispatch_pending(), 0)
        self.assertEqual(await self.service.reconcile(identity), {"status": "ready", "generation": 1})
        self.service.connect.assert_not_awaited()

        self.service.connect.side_effect = OSError("Isolated test has no Temporal server.")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost", headers=signed_headers("admin"),
        ) as client:
            restored = await client.post(path + "/migrate", json={
                "revision": revision, "request_key": "restore-paused", "activate": False,
            })
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["native_state"], "paused")
            self.assertEqual(restored.json()["sync_state"], "pending")
            self.assertEqual(restored.json()["previous_harness"], paused["definition"]["harness"])
            self.assertTrue(restored.json()["legacy_paused"])
            self.assertEqual((await client.get(path + "/history")).json(), history.json())
            retired_page = (await client.get(root, params={"state": "retired"})).json()
            self.assertEqual(retired_page["automations"], [])
        self.service.connect.assert_awaited_once()

    async def test_one_youtrack_scope_get_reaches_step_03_once(self):
        from unittest.mock import patch

        from taskonaut.product_automation_context_models import ProductAutomationEventCursor as Cursor
        from taskonaut.product_automation_events import YOUTRACK_CURSOR_BASE, YOUTRACK_ENGINE

        provider = youtrack.ControlledYouTrack()
        provider.rows = {
            "token-one": [youtrack.issue("2-201", 2000)],
            "token-two": [youtrack.issue("2-301", 3000, project=youtrack.PROJECT_TWO)],
        }
        connections = youtrack.FakeConnections(
            [youtrack.youtrack_grant(youtrack.ONE),
             youtrack.youtrack_grant(youtrack.TWO, project=youtrack.PROJECT_TWO)],
            {youtrack.ONE: youtrack.INSTANCE_ONE,
             youtrack.TWO: youtrack.INSTANCE_TWO},
            youtrack.CREDENTIALS,
        )
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(youtrack.support_graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(
                youtrack.support_graph().id, draft.version, actor, transaction=db,
            )
        automation = "d" * 32
        definition = youtrack.youtrack_definition(youtrack.PROJECT_ONE)
        binding = Binding(
            id=automation, owner_id=self.owner, authority_version=self.principal.authority_version,
            source_revision=1, generation=1, state="active", sync_state="ready",
            definition_digest=definition_digest(definition), synced_generation=1,
        )
        # The same read-only connection boundary serves the native admission.
        self.database.product_connections = connections
        events = ProductAutomationEvents(
            self._configured_service(connections),
        )
        events.service.events = events
        async with self.database.sessions.begin() as db:
            db.add(binding)
            await db.flush()
            await events.service._capture_context(
                db, binding, definition, self.principal, capture=True, previous_generation=0,
            )
            await events.capture_activation(db, binding, definition)
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(
                f'INSERT INTO "{self.product}".automations (id,owner_id,revision,paused,definition) '
                "VALUES (%s,%s,1,1,%s)",
                (automation, self.owner, definition.model_dump_json()),
            )
        async with self.database.sessions.begin() as db:
            cursor = await db.get(Cursor, (automation, YOUTRACK_ENGINE))
            cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE

        with patch("app.integrations.youtrack.httpx.AsyncClient", youtrack.provider_client(provider)):
            await events._poll_youtrack(automation)
        # One scoped read of the declared SUPPORT project; the adapter scans its
        # own page to completion, and the sibling account is never queried.
        self.assertTrue(provider.requests)
        self.assertEqual(
            {(request["token"], request["method"], request["path"]) for request in provider.requests},
            {("token-one", "GET", "/api/admin/projects/0-1/issues")},
        )
        self.assertNotIn("token-two", {request["token"] for request in provider.requests})
        with psycopg.connect(POSTGRES) as admin:
            rows = admin.execute(
                f'SELECT status, context FROM "{self.product}".automation_events '
                "WHERE automation_id=%s", (automation,),
            ).fetchall()
        self.assertEqual([row[0] for row in rows], [PENDING])
        saved = json.loads(rows[0][1])
        self.assertEqual(saved["verified_instance_id"], youtrack.ONE)
        self.assertEqual(saved["project"], youtrack.PROJECT_ONE)

        item = "2-201"
        # The page key names the adapter instance; the inbox stores the grant ID.
        occurrence = "event:" + automation + ":" + hashlib.sha256(
            f"youtrack:{youtrack.INSTANCE_ONE}:{item}".encode(),
        ).hexdigest()
        result = await events.admit(occurrence)
        self.assertEqual(result["status"], "admitted", result)
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, result["turn_id"])
            visits = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == result["turn_id"],
            ).order_by(AgentGraphVisit.ordinal))).all())
            admission = await db.get(AgentGraphAdmission, result["turn_id"])
            turn = await db.get(Turn, result["turn_id"])
            binding_row, _ = await self.database.graphs.binding(db, result["turn_id"])
            turns = await db.scalar(select(func.count()).select_from(Turn))
        self.assertEqual(run.node_id, "support")
        self.assertEqual([visit.node_id for visit in visits], ["support"])
        self.assertEqual(turn.model, youtrack.SUPPORT_MODEL)
        self.assertEqual(json_entry(admission), "first")
        assert binding_row.selection is not None
        self.assertEqual(binding_row.selection.model, youtrack.SUPPORT_MODEL)
        # A repeated page and the same event never start a second turn.
        with patch("app.integrations.youtrack.httpx.AsyncClient", youtrack.provider_client(provider)):
            await events._poll_youtrack(automation)
        again = await events.admit(occurrence)
        self.assertEqual(again["status"], "admitted", again)
        self.assertEqual(again["turn_id"], result["turn_id"])
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), turns)
        with psycopg.connect(POSTGRES) as admin:
            self.assertEqual(admin.execute(
                f'SELECT count(*) FROM "{self.product}".automation_events WHERE automation_id=%s',
                (automation,),
            ).fetchone()[0], 1)
        events.service.connect.assert_not_awaited()

    def _configured_service(self, connections):
        service = ProductAutomationService(
            self.database, self.identity, self.native_settings, AsyncMock(),
            connections=connections, workspace=None,
        )
        return service

    async def test_the_canonical_cron_handler_records_the_declared_visit(self):
        scheduled = datetime.now(UTC).replace(microsecond=0)
        occurrence = self.occurrence(scheduled)
        result = await self.service.admit(
            self.automation, 1, 1, "cron", occurrence, scheduled.isoformat(),
        )
        self.assertEqual(result["status"], "admitted", result)
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, result["turn_id"])
            visits = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == result["turn_id"],
            ).order_by(AgentGraphVisit.ordinal))).all())
            admission = await db.get(AgentGraphAdmission, result["turn_id"])
            turn = await db.get(Turn, result["turn_id"])
            binding, _ = await self.database.graphs.binding(db, result["turn_id"])
            session = await db.get(Session, result["session_id"])
        self.assertEqual(run.node_id, "cron_step")
        self.assertEqual([visit.node_id for visit in visits], ["cron_step"])
        self.assertEqual(turn.model, CRON_MODEL)
        self.assertEqual(json_entry(admission), "first")
        assert binding.selection is not None
        self.assertEqual(binding.selection.model, CRON_MODEL)
        self.assertEqual(session.surface, "automation")

    async def test_the_canonical_cron_admission_retains_false_launch_parameters(self):
        from taskonaut.agent_graph_instance import admitted_parameters

        # A typed false is a real supplied value; an omitted map stays absent.
        self.assertEqual(self.definition.parameters, {"interactive": False})
        missing = Definition.model_validate(
            self.definition.model_dump(mode="json", exclude={"parameters"}),
        )
        self.assertIsNone(missing.parameters)
        self.assertNotIn("parameters", missing.model_dump(mode="json"))
        self.assertNotEqual(definition_digest(missing), definition_digest(self.definition))
        exact = Definition.model_validate({
            **self.definition.model_dump(mode="json"),
            "parameters": {"note": " leading and trailing spaces "},
        })
        self.assertEqual(exact.parameters, {"note": " leading and trailing spaces "})

        scheduled = datetime.now(UTC).replace(microsecond=0)
        occurrence = self.occurrence(scheduled)
        result = await self.service.admit(
            self.automation, 1, 1, "cron", occurrence, scheduled.isoformat(),
        )
        self.assertEqual(result["status"], "admitted", result)
        async with self.database.sessions() as db:
            # The runtime question policy reads this persisted admission snapshot;
            # an unbound declaration must still retain its supplied false.
            self.assertEqual(
                await admitted_parameters(self.database, db, result["turn_id"]),
                {"interactive": False},
            )

        # An undeclared value is refused before a run, never silently dropped.
        await self.assert_nothing_recorded(lambda: self._configuration_call(
            self.definition.model_copy(update={"parameters": {"undeclared": True}}),
        ))

    async def test_the_verified_event_instance_records_step_03_and_refuses_another_sender(self):

        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(event_graph(), 0, actor, transaction=db)
            await self.database.graphs.publish(event_graph().id, draft.version, actor, transaction=db)
        automation = "b" * 32
        definition = Definition.model_validate({
            "name": "Support events", "prompt": "Handle the support event.",
            "triggers": [{"id": "mention", "event": SLACK_EVENT.model_dump(mode="json")}],
            "graph": {"id": "event-ingress", "revision": 1},
            # Tool selections stay unrelated to the event source.
            "connection_ids": [], "harness": CORE_IDENTITY,
        })
        binding = Binding(
            id=automation, owner_id=self.owner,
            authority_version=self.principal.authority_version, source_revision=1,
            generation=1, state="active", sync_state="ready",
            definition_digest=definition_digest(definition), synced_generation=1,
        )
        events = ProductAutomationService(
            self.database, self.identity, EventSettings(self.native_settings),
            AsyncMock(), workspace=None,
        )
        inbox = ProductAutomationEvents(events)
        events.events = inbox
        events.connections = SlackBoundary()
        async with self.database.sessions.begin() as db:
            db.add(binding)
            await db.flush()
            await events._capture_context(
                db, binding, definition, self.principal, capture=True, previous_generation=0,
            )
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(
                f'INSERT INTO "{self.product}".automations (id,owner_id,revision,paused,definition) '
                "VALUES (%s,%s,1,1,%s)",
                (automation, self.owner, definition.model_dump_json()),
            )

        payload = {
            "type": "event_callback", "event_id": "Ev0001", "team_id": "T1",
            "event": {"type": "message", "channel": "C1234567890", "text": "hi",
                      "ts": "1234567890.123456", "user": "U12345678"},
        }
        context = inbox.match(definition, "slack", payload)
        assert context is not None

        async def accept(instance_id, delivery):
            async with self.database.sessions.begin() as db:
                await events._writer(db)
                row = await events._row(db, automation)
                return await inbox.accept_in(db, row, delivery, dict(context), instance_id=instance_id)

        def occurrence(delivery):
            return "event:" + automation + ":" + hashlib.sha256(delivery.encode()).hexdigest()

        support_delivery = "slack:T1:app-support:Ev0001"
        self.assertEqual(await accept(SUPPORT, support_delivery), "accepted")
        result = await inbox.admit(occurrence(support_delivery))
        self.assertEqual(result["status"], "admitted", result)
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, result["turn_id"])
            visits = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == result["turn_id"],
            ).order_by(AgentGraphVisit.ordinal))).all())
            admission = await db.get(AgentGraphAdmission, result["turn_id"])
            turn = await db.get(Turn, result["turn_id"])
            binding_row, _ = await self.database.graphs.binding(db, result["turn_id"])
            session = await db.get(Session, result["session_id"])
            turns = await db.scalar(select(func.count()).select_from(Turn))
            sessions = await db.scalar(select(func.count()).select_from(Session))
        self.assertEqual(run.node_id, "support")
        self.assertEqual([visit.node_id for visit in visits], ["support"])
        self.assertEqual(turn.model, CRON_MODEL)
        self.assertEqual(json_entry(admission), "first")
        assert binding_row.selection is not None
        self.assertEqual(binding_row.selection.model, CRON_MODEL)
        self.assertEqual(session.surface, "automation")

        # A different installation that correctly presents itself must not
        # start step 03 and must leave no partial turn behind.
        other_delivery = "slack:T1:app-other:Ev0002"
        payload_other = {**payload, "event_id": "Ev0002"}
        other_context = inbox.match(definition, "slack", payload_other)
        assert other_context is not None
        async with self.database.sessions.begin() as db:
            await events._writer(db)
            row = await events._row(db, automation)
            self.assertEqual(
                await inbox.accept_in(db, row, other_delivery, other_context, instance_id=OTHER),
                "accepted",
            )
        refused = await inbox.admit(occurrence(other_delivery))
        self.assertEqual(refused["status"], "blocked", refused)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), turns)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Session)), sessions)
            blocked = await db.get(Occurrence, occurrence(other_delivery))
            self.assertEqual(blocked.status, "blocked")
            self.assertIn("declares no entry for the verified source", blocked.detail)

    async def test_mapped_webhook_http_acknowledges_only_a_saved_version_and_pins_typed_inputs(self):
        source = EventTrigger.model_validate({
            "provider": "webhook", "event": "approved",
            "webhook_mapping": {
                "event_path": ["event", "state"], "resource_path": ["item", "id"],
                "version_path": ["item", "revision"], "success_status": 200,
                "inputs": [
                    {"name": "ref", "path": ["item", "id"], "type": "string"},
                    {"name": "bug", "path": ["item", "bug"], "type": "boolean"},
                ],
            },
        })
        original = event_graph().model_dump(mode="json")
        original["entries"][0].update({"connection_id": "", "event": source.model_dump(mode="json")})
        original["nodes"][1]["inputs"] = {"is_bug": {"kind": "input", "key": "bug"}}
        manifest = AgentGraphDefinition.model_validate(original)
        events, automation, application, url, headers = await self._publish_webhook(source, manifest)
        request = {"event": {"state": "approved"}, "item": {"id": "W-42", "revision": 1, "bug": True}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
            refused = await client.post(url, json=request)
            self.assertEqual(refused.status_code, 401)
            invalid = await client.post(url, headers=headers, json=request | {
                "item": request["item"] | {"bug": 1},
            })
            self.assertEqual(invalid.status_code, 422)
            accepted = await client.post(url, headers=headers, json=request | {"entry_node_id": "first"})
            self.assertEqual((accepted.status_code, accepted.json()), (200, {"status": "accepted"}))
            async with self.database.sessions() as db:
                occurrence = await db.scalar(text(
                    f'SELECT occurrence FROM "{self.product}".automation_events WHERE automation_id=:id'
                ), {"id": automation})
            run = await events.admit(occurrence)
            self.assertEqual(run["status"], "admitted", run)
            duplicate = await client.post(url, headers=headers, json=request | {"unselected": "changed"})
            self.assertEqual((duplicate.status_code, duplicate.json()), (200, {"status": "duplicate"}))
            conflict = await client.post(url, headers=headers, json=request | {
                "item": request["item"] | {"bug": False},
            })
            self.assertEqual(conflict.status_code, 409)
            updated = await client.post(url, headers=headers, json=request | {
                "item": request["item"] | {"revision": 2},
            })
            self.assertEqual((updated.status_code, updated.json()), (200, {"status": "accepted"}))
        async with self.database.sessions() as db:
            graph_run = await db.get(AgentGraphRun, run["turn_id"])
            self.assertEqual(graph_run.node_id, "support")
            binding, _ = await self.database.graphs.binding(db, run["turn_id"])
            scope = RunScope(run["session_id"], run["turn_id"], self.owner, CRON_MODEL, graph=binding)
            inputs = await self.database.graphs.resolve_node_inputs(db, scope, manifest.node("support"), {}, manifest)
            self.assertEqual(inputs, {"is_bug": True})
            self.assertEqual(await db.scalar(select(func.count()).select_from(Occurrence).where(
                Occurrence.automation_id == automation,
            )), 1)

    async def _publish_webhook(self, source, manifest):
        definition = Definition.model_validate({
            "name": "External intake", "prompt": "Evaluate the admitted inputs.",
            "triggers": [{"id": "request", "event": source}],
            "graph": {"id": manifest.id, "revision": 1}, "harness": CORE_IDENTITY,
        })
        automation = "c" * 32
        receiver_credential = secrets.token_urlsafe(32)
        events = ProductAutomationEvents(self.service)
        self.service.events = events
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, self.owner)
            draft = await self.database.graphs.save(manifest, 0, actor, transaction=db)
            await self.database.graphs.publish(manifest.id, draft.version, actor, transaction=db)
            binding = Binding(
                id=automation, owner_id=self.owner, authority_version=self.principal.authority_version,
                source_revision=1, generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(definition), synced_generation=1,
            )
            db.add(binding)
            await db.flush()
            await db.execute(text(
                f'INSERT INTO "{self.product}".automation_webhooks VALUES (:id, :provider, :value)'
            ), {"id": automation, "provider": "webhook", "value": self.identity.legacy_security.encrypt(receiver_credential)})
            await self.service.graph_configuration(db, self.owner, definition, selection_source="new")
            await self.service._capture_context(
                db, binding, definition, self.principal, capture=True, previous_generation=0,
            )
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(
                f'INSERT INTO "{self.product}".automations (id,owner_id,revision,paused,definition) '
                "VALUES (%s,%s,1,1,%s)",
                (automation, self.owner, definition.model_dump_json()),
            )
        application = FastAPI()
        application.include_router(event_routes(events))
        url = f"/hooks/automations/{automation}/webhook"
        return events, automation, application, url, {"X-Webhook-Secret": receiver_credential}

    async def test_connector_filters_before_replay_safe_graph_admission(self):
        source = EventTrigger.model_validate({
            "provider": "webhook", "event": "alert.firing",
            "webhook_connector": {
                "name": "Monitoring",
                "envelope": {"title": ["commonLabels", "alertname"], "state": ["status"]},
                "events": [{"id": "alert.firing", "label": "Page on call", "where": [
                    {"path": ["status"], "one_of": ["firing"]},
                    {"path": ["commonLabels", "severity"], "one_of": ["critical"]},
                ]}],
            },
        })
        original = event_graph().model_dump(mode="json")
        original["entries"][0].update({"connection_id": "", "event": source.model_dump(mode="json")})
        manifest = AgentGraphDefinition.model_validate(original)
        events, automation, application, url, headers = await self._publish_webhook(source, manifest)
        request = {"status": "firing", "commonLabels": {"severity": "critical", "alertname": "DatabaseDown"},
                   "entry_node_id": "first", "private": "do-not-project"}
        security = self.identity.legacy_security
        sid = "connector-preview"
        cookie = security.signer.dumps({
            "sid": sid, "role": "admin", "method": "password", "user_id": self.owner, "auth_version": 1,
        })
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost",
            cookies={"workspace_session": cookie}, headers={"origin": "http://localhost"},
        ) as owner:
            validate = "/api/product/automations/validate-connector"
            catalogue = source.webhook_connector.model_dump(mode="json", exclude_none=True)
            self.assertEqual((await owner.post(validate, json=catalogue)).status_code, 403)
            owner.headers["x-csrf-token"] = security.csrf(sid)
            self.assertEqual((await owner.post(validate, json=catalogue | {"events": []})).status_code, 422)
            validated = await owner.post(validate, json=catalogue)
            self.assertEqual(validated.json(), source.webhook_connector.model_dump(mode="json"))
            preview = await owner.post(
                f"/api/product/automations/{automation}/test-event", json={"provider": "webhook", "payload": request},
            )
            self.assertEqual(preview.status_code, 200)
            self.assertIs(preview.json()["started"], False)
            self.assertEqual(preview.json()["context"]["matched_trigger_ids"], ["request"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
            refused = await client.post(url, json=request)
            self.assertEqual(refused.status_code, 401)
            for body, expected in (
                (request | {"status": "resolved"}, "ignored"),
                (request | {"commonLabels": {"severity": "warning"}}, "ignored"),
                (request, "accepted"), (dict(reversed(request.items())), "duplicate"),
            ):
                response = await client.post(url, headers=headers, json=body)
                self.assertEqual((response.status_code, response.json()), (202, {"status": expected}))
        async with self.database.sessions() as db:
            occurrence, context = (await db.execute(text(
                f'SELECT occurrence, context FROM "{self.product}".automation_events '
                "WHERE automation_id=:id AND status='native_pending'"
            ), {"id": automation})).one()
            self.assertEqual(json.loads(context), preview.json()["context"] | {"native_generation": 1})
            self.assertEqual(json.loads(context)["title"], "DatabaseDown")
            self.assertNotIn("do-not-project", context)
        run = await events.admit(occurrence)
        self.assertEqual(run["status"], "admitted", run)
        async with self.database.sessions() as db:
            graph_run = await db.get(AgentGraphRun, run["turn_id"])
            self.assertEqual(graph_run.node_id, "support")
            self.assertEqual(await db.scalar(select(func.count()).select_from(Occurrence).where(
                Occurrence.automation_id == automation,
            )), 1)


def json_entry(admission):
    import json

    return json.loads(admission.manifest)["entry_node_id"]


if __name__ == "__main__":  # pragma: no cover - unittest discovery entrypoint
    unittest.main()
