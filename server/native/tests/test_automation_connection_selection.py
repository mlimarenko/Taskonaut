"""Automations select exact connection grants; no provider kind or default widens them."""

import json
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DeterministicNode,
    GraphEntry,
    InputBinding,
)
from taskonaut.contracts import Grant
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, User
from taskonaut.product_automation_context_models import ProductAutomationExecutionContext as ExecutionContext
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import (
    CONTEXT_FORMAT,
    ProductAutomationEvents,
    ProductAutomationWebhookInfo,
    WebhookSetup,
)
from taskonaut.product_automation_models import ProductAutomationBinding as Binding
from taskonaut.product_automations import ProductAutomationService, Save, definition_digest
from taskonaut.product_config import CORE_IDENTITY

from app.automation_providers import PROVIDERS
from app.automation_sources import EventTrigger

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
D = "44444444-4444-4444-8444-444444444444"
OWNER = "owner"
AUTHORITY = "c" * 64


def slack_grant(identity: str, *, access: str = "organization", owner: str | None = None) -> Grant:
    return Grant(
        id=identity, kind="slack", revision=1, credential="", read_only=False,
        policy={"require_approval": False, "excluded_tools": [], "product": {
            "provider": "slack", "personal_owner": owner, "access": access, "repository_id": None,
        }},
    )


def github_grant(identity: str) -> Grant:
    return Grant(
        id=identity, kind="github", revision=1, credential="", read_only=False,
        policy={"require_approval": False, "excluded_tools": [], "product": {
            "provider": "github", "personal_owner": None, "access": "organization", "repository_id": 1,
        }},
    )


PLANFIX_ENDPOINT = "https://acme.planfix.com/rest"
PLANFIX_EVENT = EventTrigger(
    provider="planfix", event="task.ready", account=PLANFIX_ENDPOINT, project="7",
)


def planfix_grant(identity: str) -> Grant:
    return Grant(
        id=identity, kind="planfix", revision=1, credential="", read_only=True,
        policy={"require_approval": False, "excluded_tools": [], "product": {
            "provider": "planfix", "personal_owner": None, "access": "organization",
            "repository_id": None, "authority": "planfix-authority", "project_id": 7,
            "base_url": PLANFIX_ENDPOINT, "write": False,
        }},
    )


def planfix_definition(selection: list[str]) -> Definition:
    return Definition(
        name="Planfix ready", prompt="Read the ready task.",
        triggers=[{"id": "ready", "event": PLANFIX_EVENT}],
        graph={"id": "planfix-ready", "revision": 1}, connection_ids=selection,
        harness=CORE_IDENTITY,
    )


def planfix_graph() -> AgentGraphDefinition:
    node = DeterministicNode(
        id="read", label="Read ready task", outcomes=("success",),
        operation="planfix_task_read", grant_id=A,
        inputs={"task_id": InputBinding(kind="input", key="task_id")},
    )
    return AgentGraphDefinition(
        id="planfix-ready", name="Planfix ready", entry_node_id="read",
        entries=(GraphEntry(
            id="ready", kind="event", target_node_id="read",
            connection_id=A, event=PLANFIX_EVENT,
        ),),
        nodes=(node,),
        edges=(AgentEdge(id="done", source_node_id="read", on_outcome="success", target_node_id=None),),
    )


def historical_graph() -> AgentGraphDefinition:
    """A published revision that predates declared entry sources."""
    return AgentGraphDefinition(
        id="review", name="Review cycle", entry_node_id="first",
        nodes=(AgentNode(
            id="first", label="01", outcomes=("done",),
            selection=ModelSelection(model="review-model"), instructions="Review the pending change.",
        ),),
        edges=(AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id=None),),
    )


class Connections:
    """The catalog returns only the exact grants requested."""

    def __init__(self, grants=(), installations=None):
        self.grants = list(grants)
        self.installations = dict(installations or {})
        self.selections: list[list[str]] = []

    async def resolve_grants(self, actor_id, selections, *, shared_session=False, surface="web", db=None):
        self.selections.append(list(selections))
        chosen: dict[str, Grant] = {}
        for selection in dict.fromkeys(selections):
            matches = [grant for grant in self.grants if grant.id == selection]
            if not matches:
                raise HTTPException(
                    403, "A selected product account changed or is unavailable on this surface.",
                )
            chosen.update((grant.id, grant) for grant in matches)
        return sorted(chosen.values(), key=lambda grant: grant.id)

    async def slack_installation_for_grant(self, grant, *, db=None):
        value = self.installations.get(grant.id)
        if not isinstance(value, dict):
            raise HTTPException(409, "This Slack account has no current installation.")
        return dict(value)


class PlanfixConnections(Connections):
    async def instance_id_for_grant(self, grant, *, db=None):
        return f"instance-{grant.id}"


class WideningConnections(Connections):
    """Returns the sibling accounts a provider-name selection would have chosen."""

    async def resolve_grants(self, actor_id, selections, *, shared_session=False, surface="web", db=None):
        self.selections.append(list(selections))
        return sorted(self.grants, key=lambda grant: grant.id)


def definition(connection_ids=(), *, triggers=None):
    return Definition.model_validate({
        "name": "Review cycle",
        "prompt": "Review the pending change.",
        "triggers": triggers or [{"id": "daily", "schedule": {"frequency": "daily", "time": "09:00"}}],
        "graph": {"id": "review", "revision": 1},
        "connection_ids": list(connection_ids),
        "harness": CORE_IDENTITY,
    })


def slack_definition(connection_ids=()):
    return definition(connection_ids, triggers=[{
        "id": "slack", "event": {"provider": "slack", "event": "message.posted", "channel_id": "C1234567890"},
    }])


def webhook_definition():
    return definition((), triggers=[{"id": "hook", "event": {"provider": "webhook", "event": "*"}}])


class AutomationConnectionSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE TABLE automation_runs (occurrence TEXT PRIMARY KEY, automation_id TEXT, "
                "outcome TEXT, created_at TEXT)"
            ))
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        directory = tempfile.TemporaryDirectory(prefix="automation-connections-")
        self.addCleanup(directory.cleanup)
        self.slack_settings = SimpleNamespace(
            slack_signing_secret="signing-secret", slack_bot_enabled=True, slack_session_users="*",
        )
        async with self.sessions.begin() as db:
            db.add(User(
                id=OWNER, username="owner", display_name="Owner",
                password="unused", role="member", enabled=True, auth_version=1,
            ))
        self.service: ProductAutomationService | None = None

    def service_for(self, connections=None) -> ProductAutomationService:
        database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(temporal_queue="queue"),
            engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
            admit_automation=AsyncMock(),
            automation_session=AsyncMock(),
            resolve_grants=AsyncMock(return_value=[]),
            graphs=SimpleNamespace(
                resolve=AsyncMock(return_value=(None, SimpleNamespace(entries=()), "worker")),
                # Historical revisions keep their recorded bytes and declare no
                # entry sources; the source falls back to the saved selection.
                available=AsyncMock(return_value=SimpleNamespace(
                    definition=historical_graph().model_dump_json(),
                )),
                executable=AsyncMock(return_value=SimpleNamespace(
                    definition=historical_graph().model_dump_json(),
                )),
                retain=AsyncMock(return_value=SimpleNamespace()),
            ),
        )
        self.database = database
        service = ProductAutomationService(
            database, SimpleNamespace(schema="test"), self.slack_settings, AsyncMock(), connections=connections,
        )
        # SQLite has no product schema; the admission queries use the legacy receipt table.
        service._table = lambda name: name
        self.service = service
        return service

    async def add_binding(self, identity: str, value: Definition, generation: int = 1) -> None:
        async with self.sessions.begin() as db:
            db.add(Binding(
                id=identity, owner_id=OWNER, authority_version=AUTHORITY, source_revision=1,
                generation=generation, state="active", sync_state="ready",
                definition_digest=definition_digest(value),
            ))

    async def test_repository_preflight_cannot_substitute_another_grant(self):
        repository = {"repository_id": 12, "repository": "owner/repo", "repo_url": "https://github.com/owner/repo"}
        connections = SimpleNamespace(resolve_repository=AsyncMock(return_value={**repository, "connection_id": B}))
        service = self.service_for(connections)
        service.identity.require_current = AsyncMock(return_value=SimpleNamespace(id=OWNER))
        body = Save.model_validate({
            "revision": 0, "request_key": "save-repository",
            "definition": {**definition([A]).model_dump(), "repo_url": repository["repo_url"]},
        })
        with self.assertRaises(HTTPException) as denied:
            await service.repository_preflight(object(), "create", None, body, "http", "fingerprint", None)
        self.assertEqual(denied.exception.status_code, 409)
        self.assertEqual(connections.resolve_repository.await_args.kwargs["connection_ids"], [A])

    async def capture(self, identity: str, value: Definition, generation: int = 1) -> list[str]:
        service = self.service
        assert service is not None
        async with self.sessions.begin() as db:
            binding = await db.get(Binding, identity)
            binding.generation = generation
            await service._capture_context(
                db, binding, value, SimpleNamespace(id=OWNER), capture=True,
                previous_generation=generation - 1,
            )
        async with self.sessions() as db:
            row = await db.get(ExecutionContext, (identity, generation))
            return json.loads(row.connection_ids)

    def test_authoring_names_exact_connections_only(self):
        chosen = definition([A, B])
        self.assertEqual(chosen.connection_ids, [A, B])
        # No implicit four-provider cap: five grants of one provider kind are allowed.
        fifth = "99999999-9999-4999-8999-999999999999"
        self.assertEqual(definition([A, B, C, D, fifth]).connection_ids, [A, B, C, D, fifth])
        with self.assertRaises(ValidationError):
            Definition.model_validate({
                "name": "Review cycle", "prompt": "Review the pending change.",
                "triggers": [{"id": "daily", "schedule": {}}], "plugins": ["slack"],
            })
        with self.assertRaises(ValidationError):
            Definition.model_validate({
                "name": "Review cycle", "prompt": "Review the pending change.",
                "triggers": [{"id": "daily", "schedule": {}}], "connection_ids": ["slack"],
            })
        with self.assertRaises(ValidationError):
            Definition.model_validate({
                "name": "Review cycle", "prompt": "Review the pending change.",
                "triggers": [{"id": "daily", "schedule": {}}],
                "connection_ids": [A] + [f"{index:08d}-1111-4111-8111-111111111111" for index in range(1, 31)],
            })

    def test_saved_selection_drives_the_definition_digest(self):
        first, second = definition([A]), definition([B])
        self.assertNotEqual(definition_digest(first), definition_digest(second))
        # A save round-trip keeps the same selection and the same digest.
        round_trip = Definition.model_validate(first.model_dump(mode="json"))
        self.assertEqual(definition_digest(round_trip), definition_digest(first))
        self.assertNotIn("plugins", first.model_dump())

    def test_normalize_sorts_and_deduplicates_exact_connections(self):
        service = self.service_for()
        self.assertEqual(service.normalize_definition(definition([B, A, A])).connection_ids, [A, B])

    async def test_two_schedules_keep_their_exact_connection_after_sibling_enrollment(self):
        first, second, sibling = slack_grant(A), slack_grant(B), slack_grant(C)
        connections = Connections([first, second])
        service = self.service_for(connections)
        await self.add_binding("a" * 32, definition([A]))
        await self.add_binding("b" * 32, definition([B]))
        self.assertEqual(await self.capture("a" * 32, definition([A])), [A])
        self.assertEqual(await self.capture("b" * 32, definition([B])), [B])
        # A sibling of the same provider kind appears after both were activated.
        connections.grants.append(sibling)
        self.assertEqual(await self.capture("a" * 32, definition([A]), generation=2), [A])
        self.assertEqual(await self.capture("b" * 32, definition([B]), generation=2), [B])
        self.assertEqual(connections.selections, [[A], [B], [A], [B]])
        self.assertTrue(all(len(selection) == 1 for selection in connections.selections))
        self.assertEqual(service.database.graphs.resolve.await_count, 0)

    async def test_activation_refuses_a_removed_or_swapped_connection(self):
        self.service_for(Connections([slack_grant(B)]))
        await self.add_binding("a" * 32, definition([A]))
        with self.assertRaises(HTTPException) as error:
            await self.capture("a" * 32, definition([A]))
        self.assertEqual(error.exception.status_code, 403)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(ExecutionContext, ("a" * 32, 1)))

    async def test_activation_refuses_a_provider_wide_result(self):
        self.service_for(WideningConnections([slack_grant(A), slack_grant(B)]))
        await self.add_binding("a" * 32, definition([A]))
        with self.assertRaises(HTTPException) as error:
            await self.capture("a" * 32, definition([A]))
        self.assertEqual(error.exception.status_code, 409)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(ExecutionContext, ("a" * 32, 1)))

    async def test_planfix_source_grant_must_be_in_the_execution_selection(self):
        connections = PlanfixConnections([planfix_grant(A), planfix_grant(B)])
        service = self.service_for(connections)
        manifest = planfix_graph()
        service.database.graphs.executable = AsyncMock(
            return_value=SimpleNamespace(definition=manifest.model_dump_json()),
        )
        service.database.graphs.resolve = AsyncMock(return_value=(None, manifest, "read"))
        service.events = ProductAutomationEvents(service)
        service.events._webhooks = AsyncMock(return_value={"planfix": "sealed-synthetic-receiver"})

        for identity, selection in (("4" * 32, []), ("5" * 32, [B])):
            value = planfix_definition(selection)
            await self.add_binding(identity, value)
            async with self.sessions.begin() as db:
                binding = await db.get(Binding, identity)
                with self.assertRaises(HTTPException) as denied:
                    await service._capture_context(
                        db, binding, value, SimpleNamespace(id=OWNER), capture=True,
                        previous_generation=0,
                    )
            self.assertEqual(denied.exception.status_code, 409)
            async with self.sessions() as db:
                self.assertIsNone(await db.get(ExecutionContext, (identity, 1)))

        positive = planfix_definition([A])
        await self.add_binding("6" * 32, positive)
        self.assertEqual(await self.capture("6" * 32, positive), [A])
        async with self.sessions() as db:
            binding = await db.get(Binding, "6" * 32)
            selected, _workspace = await service._execution_context(
                db, binding, SimpleNamespace(id=OWNER), positive,
            )
        self.assertEqual(selected, [A])

        for identity, selection in (("7" * 32, []), ("8" * 32, [B])):
            value = planfix_definition(selection)
            await self.add_binding(identity, value)
            async with self.sessions.begin() as db:
                binding = await db.get(Binding, identity)
                captured = await service.events.capture_authority(db, binding, value)
                workspace = {"format": CONTEXT_FORMAT, "workspace": {}, "events": captured}
                db.add(ExecutionContext(
                    automation_id=identity, generation=1, owner_id=OWNER,
                    authority_version=AUTHORITY, connection_ids=json.dumps(selection),
                    workspace_context=json.dumps(workspace),
                    fingerprint=service._context_fingerprint(
                        identity, 1, OWNER, AUTHORITY, selection, workspace,
                    ),
                ))
            service.database.admit_automation = AsyncMock()
            async with self.sessions() as db:
                binding = await db.get(Binding, identity)
                with self.assertRaises(HTTPException) as denied:
                    await service._execution_context(
                        db, binding, SimpleNamespace(id=OWNER), value,
                    )
            self.assertEqual(denied.exception.status_code, 409)
            service.database.admit_automation.assert_not_awaited()

    async def test_admission_refuses_a_definition_that_differs_from_the_saved_connection(self):
        service = self.service_for(Connections([slack_grant(A), slack_grant(B)]))
        saved_definition = definition([B])
        await self.add_binding("a" * 32, saved_definition)
        async with self.sessions.begin() as db:
            db.add(ExecutionContext(
                automation_id="a" * 32, generation=1, owner_id=OWNER, authority_version=AUTHORITY,
                connection_ids=json.dumps([A]), workspace_context="{}",
                fingerprint=service._context_fingerprint("a" * 32, 1, OWNER, AUTHORITY, [A], {}),
            ))
        async with self.sessions() as db:
            binding = await db.get(Binding, "a" * 32)
            with self.assertRaises(HTTPException) as error:
                await service._execution_context(db, binding, None, saved_definition)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail, "The saved connection selection changed.")

    async def test_slack_authority_uses_one_exact_installation_per_selected_grant(self):
        # Two accounts on the same team stay distinct through their installation authority.
        connections = Connections(
            [slack_grant(A), slack_grant(B)],
            {A: {"team_id": "T1", "authority": "app-one"}, B: {"team_id": "T1", "authority": "app-two"}},
        )
        events = ProductAutomationEvents(self.service_for(connections))
        captured = await events._slack_authority(None, OWNER, slack_definition([A, B]))
        self.assertEqual(captured, {
            "grant_ids": [A, B],
            "installations": {
                A: {"team_id": "T1", "authority": "app-one"},
                B: {"team_id": "T1", "authority": "app-two"},
            },
        })
        self.assertEqual(connections.selections, [[A, B]])
        # A historical revision without entries is read through the production
        # availability check, not decoded from a synthetic object.
        reference = events.service.database.graphs.executable.await_args.args[1]
        self.assertEqual((reference.id, reference.revision), ("review", 1))

    async def test_slack_authority_refuses_absent_ambiguous_or_unselected_accounts(self):
        unlocated = Connections([slack_grant(A)], {A: {"team_id": "T1"}})
        events = ProductAutomationEvents(self.service_for(unlocated))
        with self.assertRaises(HTTPException) as absent:
            await events._slack_authority(None, OWNER, slack_definition([A]))
        self.assertEqual(absent.exception.status_code, 409)
        self.assertIn("installation authority", absent.exception.detail)

        duplicated = Connections(
            [slack_grant(A), slack_grant(B)],
            {A: {"team_id": "T1", "authority": "same"}, B: {"team_id": "T1", "authority": "same"}},
        )
        events = ProductAutomationEvents(self.service_for(duplicated))
        with self.assertRaises(HTTPException) as ambiguous:
            await events._slack_authority(None, OWNER, slack_definition([A, B]))
        self.assertEqual(ambiguous.exception.status_code, 409)
        self.assertIn("same installation authority", ambiguous.exception.detail)

        # A Slack event source needs a selected Slack account, not a provider kind.
        events = ProductAutomationEvents(self.service_for(Connections([github_grant(A)])))
        with self.assertRaises(HTTPException) as unselected:
            await events._slack_authority(None, OWNER, slack_definition([A]))
        self.assertEqual(unselected.exception.status_code, 409)

        personal = Connections([slack_grant(A, owner=OWNER)], {A: {"team_id": "T1", "authority": "x"}})
        events = ProductAutomationEvents(self.service_for(personal))
        with self.assertRaises(HTTPException) as owned:
            await events._slack_authority(None, OWNER, slack_definition([A]))
        self.assertEqual(owned.exception.status_code, 409)

    async def test_validate_authority_refuses_a_mismatched_saved_selection(self):
        connections = Connections(
            [slack_grant(A), slack_grant(B)],
            {A: {"team_id": "T1", "authority": "app-one"}, B: {"team_id": "T1", "authority": "app-two"}},
        )
        events = ProductAutomationEvents(self.service_for(connections))
        saved = {
            "providers": ["slack"], "webhooks": {},
            "slack": {"grant_ids": [A], "installations": {A: {"team_id": "T1", "authority": "app-one"}}},
        }
        with self.assertRaises(HTTPException) as error:
            await events.validate_authority(
                None, SimpleNamespace(id="a" * 32, owner_id=OWNER), slack_definition([B]), saved,
            )
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail, "Slack event authority changed after activation.")

        linked = slack_definition().model_copy(update={"session_id": C})
        for account_ids in ([], [B]):
            with (patch.object(events.service, "_chat_context", AsyncMock(return_value=(account_ids, {}))),
                  self.assertRaises(HTTPException)):
                await events.validate_authority(None, SimpleNamespace(id="a" * 32, owner_id=OWNER), linked, saved)
        with patch.object(events.service, "_chat_context", AsyncMock(return_value=([A], {}))):
            self.assertEqual(await events._slack_authority(None, OWNER, linked), saved["slack"])
        with self.assertRaises(HTTPException):
            await events._slack_authority(None, OWNER, slack_definition([]), [A])

    async def test_slack_event_requires_matching_team_and_installation_authority(self):
        service = self.service_for()
        events = ProductAutomationEvents(service)
        reference = slack_definition([A])
        await self.add_binding("a" * 32, reference)
        await self.add_binding("b" * 32, slack_definition([B]))
        contexts = {
            "a" * 32: {"format": CONTEXT_FORMAT, "workspace": {}, "events": {
                "providers": ["slack"], "webhooks": {},
                "slack": {"grant_ids": [A], "installations": {A: {"team_id": "T1", "authority": "app-one"}}},
            }},
            "b" * 32: {"format": CONTEXT_FORMAT, "workspace": {}, "events": {
                "providers": ["slack"], "webhooks": {},
                "slack": {"grant_ids": [B], "installations": {B: {"team_id": "T1", "authority": "app-two"}}},
            }},
        }
        async with self.sessions.begin() as db:
            for identity, context in contexts.items():
                db.add(ExecutionContext(
                    automation_id=identity, generation=1, owner_id=OWNER, authority_version=AUTHORITY,
                    connection_ids=json.dumps(json.loads(json.dumps(context))["events"]["slack"]["grant_ids"]),
                    workspace_context=json.dumps(context),
                    fingerprint=service._context_fingerprint(
                        identity, 1, OWNER, AUTHORITY,
                        context["events"]["slack"]["grant_ids"], context,
                    ),
                ))
        rows = {
            identity: {"id": identity, "owner_id": OWNER, "revision": 1, "paused": False,
                       "definition": slack_definition([A] if identity == "a" * 32 else [B]).model_dump_json()}
            for identity in contexts
        }
        payload = {
            "type": "event_callback", "event_id": "Ev123456", "team_id": "T1",
            "event": {"type": "message", "channel": "C1234567890", "text": "hi",
                      "ts": "1234567890.123456", "user": "U12345678"},
        }
        calls: list[str] = []

        async def record(_db, row, _delivery, _context, *, instance_id=None):
            calls.append(row["id"])
            self.assertEqual(instance_id, A if row["id"] == "a" * 32 else B)
            return "accepted"

        accept = AsyncMock(side_effect=record)
        with (
            patch.object(service, "_writer", AsyncMock()),
            patch.object(service, "_row", AsyncMock(side_effect=lambda _db, identity: rows[identity])),
            patch("taskonaut.product_automations._definition",
                  lambda row: Definition.model_validate(json.loads(row["definition"]))),
            patch.object(events, "accept_in", accept),
        ):
            self.assertEqual(await events.receive_verified(payload, authority="app-two"), {"status": "accepted"})
            self.assertEqual(calls, ["b" * 32])
            calls.clear()
            # A sibling account on the same team never triggers this subscription.
            self.assertEqual(await events.receive_verified(payload, authority="app-one"), {"status": "accepted"})
            self.assertEqual(calls, ["a" * 32])
            calls.clear()
            self.assertEqual(await events.receive_verified(payload, authority="unknown"), {"status": "ignored"})
            self.assertEqual(await events.receive_verified(payload), {"status": "ignored"})
            self.assertEqual(calls, [])

    async def test_receiver_setup_and_samples_follow_the_registered_adapter(self):
        service = self.service_for()
        service.settings.public_url = "https://automation.example"
        service.identity.require_current = AsyncMock(return_value=SimpleNamespace(id=OWNER))
        events = ProductAutomationEvents(service)
        value = definition(triggers=[
            {"id": "poll", "event": {"provider": "youtrack", "event": "issue.created", "project": "0-1"}},
            {"id": "incident", "event": {"provider": "pagerduty", "event": "incident.triggered"}},
            {"id": "custom", "event": {"provider": "webhook", "event": "alert"}},
        ])
        row = {"id": "a" * 32, "owner_id": OWNER, "definition": value.model_dump_json()}
        service._row = AsyncMock(return_value=row)
        events._webhooks = AsyncMock(return_value={})
        events._youtrack_authority = AsyncMock(return_value={})
        async with self.sessions.begin() as db:
            await db.execute(text(
                "CREATE TABLE automation_events (automation_id TEXT, status TEXT, detail TEXT, received_at TEXT, occurrence TEXT)"
            ))
        info = ProductAutomationWebhookInfo.model_validate(await events.info(OWNER, row["id"]))
        poll, incident, custom = info.providers
        self.assertTrue(poll.ready)
        self.assertEqual(poll.url, "")
        self.assertTrue(incident.secret_required)
        self.assertFalse(custom.secret_required)
        self.assertEqual(custom.url, f"https://automation.example/hooks/automations/{row['id']}/webhook")
        self.assertEqual(custom.examples[0].trigger_id, "custom")
        adapter = replace(
            PROVIDERS["webhook"], secret_required=True, example=lambda trigger, _: {"name": trigger.event},
            event_header=lambda _: "alert.created",
        )
        with patch.dict(PROVIDERS, webhook=adapter):
            info = ProductAutomationWebhookInfo.model_validate(await events.info(OWNER, row["id"]))
            custom = info.providers[-1]
            self.assertTrue(custom.secret_required)
            self.assertEqual(custom.examples[0].payload, {"name": "alert"})
            self.assertEqual(custom.examples[0].event_header, "alert.created")
            with self.assertRaises(HTTPException) as denied:
                await events.configure(OWNER, row["id"], WebhookSetup(
                    provider="webhook", request_key="setup-custom", revision=1,
                ))
            self.assertEqual(denied.exception.status_code, 422)

    async def test_generic_webhook_automation_needs_no_connection(self):
        service = self.service_for(connections=None)
        service.events = ProductAutomationEvents(service)
        events = service.events
        value = webhook_definition()
        row = {"id": "a" * 32, "owner_id": OWNER, "revision": 1, "paused": True,
               "definition": value.model_dump_json()}
        with (
            patch.object(events, "_webhooks", AsyncMock(return_value={})),
            patch.object(service, "_old_active", AsyncMock(return_value=False)),
        ):
            async with self.sessions() as db:
                blockers = await service.blockers(db, row, value)
        self.assertIn("webhook_receiver_not_configured:webhook", blockers)
        self.assertEqual([code for code in blockers if "connection" in code or code.startswith("selected_")], [])
