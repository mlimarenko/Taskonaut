"""YouTrack issue events poll one declared project-scoped grant of a published graph.

Real in these cases: the published graph (``AgentGraphs.save``/``publish`` and the
production ``available``/``resolve`` readers), ``ProductAutomationEvents``
authority capture, polling and inbox writes, and ``YouTrack.issue_event_page``
through ``YouTrack.request`` with a controlled HTTP transport. The remaining
imitations are the connector catalog and credential vault (``FakeConnections``)
and the canonical connector execution guard (``FakeExecution.call``). Temporal
dispatch is never reached; ``service.connect`` fails the test if it is.

``GraphEntry.connection_id`` is the grant ID; the adapter instance UUID is a
separate server-owned fact and never authorizes a graph entry.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.automation_sources import EventTrigger, example, normalize
from app.integrations.events import youtrack_extract
from app.connector_errors import ConnectorError
from app.integrations.youtrack import ISSUE_FIELDS, YouTrack
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    GraphEntry,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import Grant
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, User
from taskonaut.product_automation_context_models import ProductAutomationEventCursor as Cursor
from taskonaut.product_automation_context_models import ProductAutomationExecutionContext as ExecutionContext
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import (
    CONTEXT_FORMAT,
    PENDING,
    YOUTRACK_CURSOR_BASE,
    YOUTRACK_ENGINE,
    ProductAutomationEvents,
)
from taskonaut.product_automation_models import ProductAutomationBinding as Binding
from taskonaut.product_automations import definition_digest
from taskonaut.product_config import CORE_IDENTITY
from taskonaut.settings import Settings

OWNER = "owner"
AUTHORITY = "c" * 64
# Grant IDs: what authoring and graph entries name.
ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"
# Adapter instance UUIDs: a private routing detail of the connection service.
INSTANCE_ONE = "aaaaaaa1-1111-4111-8111-111111111111"
INSTANCE_TWO = "bbbbbbb2-2222-4222-8222-222222222222"
PROJECT_ONE = "0-1"
PROJECT_TWO = "0-2"
GRAPH = "support"
FOREIGN_GRAPH = "foreign"
DIALOG_MODEL = "dialog-step-model"
SUPPORT_MODEL = "support-step-model"
BILLING_MODEL = "billing-step-model"
SUPPORT_LABEL = "03"
CREDENTIALS = {
    INSTANCE_ONE: {
        "base_url": "https://youtrack.example.test", "token": "token-one", "project_ids": [PROJECT_ONE],
    },
    INSTANCE_TWO: {
        "base_url": "https://youtrack.example.test", "token": "token-two", "project_ids": [PROJECT_TWO],
    },
}


def youtrack_grant(
    identity: str, *, owner: str | None = None, project: str = PROJECT_ONE, excluded: tuple[str, ...] = (),
) -> Grant:
    return Grant(
        id=identity, kind="youtrack", revision=1, credential="", read_only=True,
        policy={"require_approval": False, "excluded_tools": list(excluded), "product": {
            "provider": "youtrack", "personal_owner": owner, "access": "organization",
            "repository_id": None, "project_id": project, "base_url": "https://youtrack.example.test",
        }},
    )


def step(identity: str, label: str, model: str, tools: tuple = ()) -> AgentNode:
    return AgentNode(
        id=identity, label=label, outcomes=("done",), selection=ModelSelection(model=model),
        instructions=f"Handle {label}.", tools=tools,
    )


SUPPORT_STEP_TOOLS = (
    ConnectorToolRef(operation="youtrack_issue_search", grant_id=ONE),
    ConnectorToolRef(operation="youtrack_issue_read", grant_id=ONE),
)


def source(entry_id: str, connection: str, project: str, literal: str, target: str) -> GraphEntry:
    return GraphEntry.model_validate({
        "id": entry_id, "kind": "event", "target_node_id": target, "connection_id": connection,
        "event": {
            "provider": "youtrack", "event": "issue.created", "project": project, "text_contains": literal,
        },
    })


def default_entries() -> tuple[GraphEntry, ...]:
    """The owner's two connections, each declared for its own project and step."""
    return (
        source("support", ONE, PROJECT_ONE, "SUPPORT", "support"),
        source("billing", TWO, PROJECT_TWO, "SUPPORT", "billing"),
        source("open", ONE, PROJECT_ONE, "", "support"),
    )


def support_graph(*, graph_id: str = GRAPH, entries: tuple[GraphEntry, ...] | None = None) -> AgentGraphDefinition:
    entries = default_entries() if entries is None else entries
    nodes = {"first": step("first", "01", DIALOG_MODEL)}
    for entry in entries:
        if entry.target_node_id == "support":
            # The declared step may carry both connector tools; they never
            # decide which connection the event source reads.
            nodes["support"] = step("support", SUPPORT_LABEL, SUPPORT_MODEL, SUPPORT_STEP_TOOLS)
        elif entry.target_node_id == "billing":
            nodes["billing"] = step("billing", "04", BILLING_MODEL)
    ordered = [nodes[node_id] for node_id in ("first", "support", "billing") if node_id in nodes]
    return AgentGraphDefinition(
        id=graph_id, name="Support", entry_node_id="first", entries=entries,
        nodes=tuple(ordered),
        edges=tuple(
            AgentEdge(id=f"{node.id}-done", source_node_id=node.id, on_outcome="done", target_node_id=None)
            for node in ordered
        ),
    )


def youtrack_definition(
    project: str, *, connection: str = ONE, text_filter: str = "SUPPORT", graph: str = GRAPH,
) -> Definition:
    return Definition.model_validate({
        "name": "New support issue",
        "prompt": "Start the support step.",
        "harness": CORE_IDENTITY,
        "connection_ids": [connection],
        "graph": {"id": graph, "revision": 1},
        "triggers": [{"id": "issues", "event": {
            "provider": "youtrack", "event": "issue.created",
            "project": project, "text_contains": text_filter,
        }}],
    })


def issue(issue_id, created, summary="SUPPORT request", *, project=PROJECT_ONE, description="Needs help"):
    return {
        "id": issue_id, "idReadable": "SUPPORT-" + issue_id.split("-")[-1], "project": {"id": project},
        "summary": summary, "description": description, "created": created, "updated": created,
    }


class FakeConnectors:
    """Catalog stand-in: the paging fixture calls one named operation directly."""

    def __init__(self, credentials, results):
        self.credentials_by_instance = dict(credentials)
        self.results = dict(results)
        self.calls: list[tuple[str, str, dict]] = []

    async def credentials(self, instance_id):
        return self.credentials_by_instance[instance_id]

    async def call(self, name, arguments, *, instance_id, run=None):
        self.calls.append((name, instance_id, dict(arguments)))
        if name != "youtrack_issue_search":
            raise AssertionError("Only the canonical read operation may run.")
        return self.results[instance_id](dict(arguments))


class FakeExecution:
    """Imitation of the canonical connector execution guard, not of the adapter.

    ``ProductAutomationEvents._youtrack_page`` passes a real adapter operation;
    this wrapper only re-runs the authorize callback the guard would recheck.
    """

    def __init__(self, adapters):
        self.adapters = adapters

    async def call(self, operation, *, authorize, recheck):
        await authorize()
        return await operation(self.adapters)


class FakeConnections:
    """Owner's exact grants, their adapter instances and the real YouTrack adapter.

    The grant catalog and credential vault are the only imitated authority here:
    ``resolve_grants`` returns exactly the requested grants, ``instance_id_for_grant``
    maps a grant ID to its adapter instance UUID, and both are re-read by the
    production code on every page. Provider traffic still runs through the real
    ``YouTrack.issue_event_page`` and ``YouTrack.request``.
    """

    def __init__(self, grants, instances, credentials, results=None):
        self.grants = list(grants)
        # grant id -> trusted connector instance id
        self.instances = dict(instances)
        self.credentials = dict(credentials)
        self.adapters = SimpleNamespace(youtrack=YouTrack(None))
        self.connectors = FakeConnectors(credentials, results or {})
        self.execution = FakeExecution(self.adapters)
        self.selections: list[list[str]] = []
        self.after_credentials = None

    async def resolve_grants(self, actor_id, selections, *, shared_session=False, surface="web", db=None):
        self.selections.append(list(selections))
        return [grant for grant in self.grants if grant.id in set(selections)]

    async def instance_id_for_grant(self, grant, *, db=None):
        return self.instances[grant.id]

    async def credentials_for_grant(self, grant, *, authorize):
        await authorize()
        if self.after_credentials is not None:
            self.after_credentials()
        return self.connectors.credentials_by_instance[self.instances[grant.id]]

    def revoke(self, identity: str) -> None:
        self.grants = [grant for grant in self.grants if grant.id != identity]


REAL_ASYNC_CLIENT = httpx.AsyncClient


async def publish_graph(graphs, actor, sessions, definition):
    async with sessions.begin() as db:
        draft = await graphs.save(definition, 0, actor, transaction=db)
        return await graphs.publish(definition.id, draft.version, actor, transaction=db)


def provider_client(provider):
    """Real httpx client over the controlled provider transport."""

    def factory(**kwargs):
        return REAL_ASYNC_CLIENT(transport=httpx.MockTransport(provider), **kwargs)

    return factory


class ControlledYouTrack:
    """One controlled provider response per bearer token; offsets slice locally."""

    def __init__(self):
        self.rows: dict[str, list[dict]] = {}
        self.status: dict[str, int] = {}
        self.requests: list[dict] = []

    def __call__(self, request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        params = dict(request.url.params)
        self.requests.append({"token": token, "method": request.method,
                              "path": request.url.path, "params": params})
        if token in self.status:
            return httpx.Response(self.status[token])
        skip, top = int(params.get("$skip", "0")), int(params.get("$top", "100"))
        return httpx.Response(200, json=self.rows.get(token, [])[skip:skip + top])


class YouTrackSourceContractTests(unittest.TestCase):
    def test_trigger_needs_exact_project_literal_filter_and_known_event(self):
        trigger = EventTrigger.model_validate({
            "provider": "youtrack", "event": "issue.created",
            "project": "0-1", "text_contains": "SUPPORT",
        })
        self.assertEqual((trigger.project, trigger.text_contains), ("0-1", "SUPPORT"))
        for invalid in (
            {"event": "issue.created", "project": "SUPPORT", "text_contains": "x"},
            {"event": "issue.updated", "project": "0-1", "text_contains": "x"},
            {"event": "issue.created", "project": "0-1", "text_contains": "x", "channel_id": "C1234567890"},
        ):
            with self.assertRaises(ValidationError):
                EventTrigger.model_validate({"provider": "youtrack", **invalid})
        # The literal filter is optional: the source still polls only this project.
        EventTrigger.model_validate({"provider": "youtrack", "event": "issue.created", "project": "0-1"})

    def test_normalize_reads_issue_identity_and_project(self):
        trigger = EventTrigger.model_validate({
            "provider": "youtrack", "event": "issue.created",
            "project": "0-1", "text_contains": "SUPPORT",
        })
        context = normalize(trigger, example(trigger))
        self.assertEqual(context["item"], "2-123")
        self.assertEqual(context["project"], "0-1")
        self.assertEqual(context["event"], "issue.created")
        self.assertIn("SUPPORT", context["body"])
        foreign = example(trigger) | {"issue": {**example(trigger)["issue"], "project": {"id": "9-9"}}}
        self.assertIsNone(normalize(trigger, foreign))
        missed = example(trigger) | {"issue": {**example(trigger)["issue"], "summary": "Other", "description": "Other"}}
        self.assertIsNone(normalize(trigger, missed))

    def test_comment_created_extract_and_mention_filters(self):
        trigger = EventTrigger.model_validate({
            "provider": "youtrack", "event": "comment.created",
            "project": "0-1", "mention": "@support-bot",
            "filters": {"labels_any": ["urgent"], "states": ["Open"]},
        })
        payload = example(trigger)
        payload["issue"]["summary"] = "Support request"
        payload["issue"]["description"] = "Issue details"
        payload["issue"]["tags"] = [{"name": "Urgent"}]
        payload["issue"]["customFields"] = [{"name": "State", "value": {"name": "Open"}}]
        payload["comment"]["text"] = "Please @support-bot check this"
        event = youtrack_extract(trigger, payload)
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, "comment.created")
        self.assertEqual(event.resource_type, "comment")
        self.assertEqual(event.labels, ("Urgent",))
        self.assertEqual(event.state, "Open")
        context = normalize(trigger, payload)
        self.assertIsNotNone(context)
        self.assertEqual(context["mention"], "@support-bot")
        # Self-mention excluded
        self_payload = {**payload, "comment": {**payload["comment"], "author": {"login": "support-bot", "id": "1-9"}}}
        self.assertIsNone(normalize(trigger, self_payload))
        # Code block mention excluded
        code_payload = {**payload, "comment": {**payload["comment"], "text": "`@support-bot`"}}
        self.assertIsNone(normalize(trigger, code_payload))
        # Non-matching state excluded
        closed_payload = {**payload, "issue": {**payload["issue"], "customFields": [{"name": "State", "value": {"name": "Closed"}}]}}
        self.assertIsNone(normalize(trigger, closed_payload))


class YouTrackPollingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="youtrack-events-")
        self.addCleanup(self.directory.cleanup)
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE TABLE automation_events (occurrence TEXT PRIMARY KEY, automation_id TEXT, "
                "revision INTEGER, context TEXT, status TEXT, detail TEXT, received_at TEXT, expires_at TEXT)"
            ))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            db.add(User(id=OWNER, username="owner", display_name="Owner", password="unused",
                        role="member", enabled=True, auth_version=1))
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name), database_url="sqlite+aiosqlite://",
            product_mode="standalone", database_schema="", default_model=DIALOG_MODEL,
            model_routes=[
                InferenceRoute(alias=model, model=model, transport="litellm")
                for model in (DIALOG_MODEL, SUPPORT_MODEL, BILLING_MODEL)
            ],
        )
        self.settings.provision_models((DIALOG_MODEL, SUPPORT_MODEL, BILLING_MODEL))
        # The production graph service over this test database: publishing,
        # availability, digest verification and entry resolution are real.
        self.graphs = AgentGraphs(SimpleNamespace(sessions=self.sessions, settings=self.settings))
        self.actor = SimpleNamespace(id=OWNER, role="member", enabled=True)
        self.provider = ControlledYouTrack()
        patcher = patch("app.integrations.youtrack.httpx.AsyncClient", provider_client(self.provider))
        patcher.start()
        self.addCleanup(patcher.stop)
        await publish_graph(self.graphs, self.actor, self.sessions, support_graph())
        self.definitions: dict[str, Definition] = {}

    async def publish(self, definition: AgentGraphDefinition):
        return await publish_graph(self.graphs, self.actor, self.sessions, definition)

    def service(self, connections) -> SimpleNamespace:
        async def row(db, identity):
            definition = self.definitions[identity]
            return {
                "id": identity, "owner_id": OWNER, "revision": 1, "paused": True,
                "definition": definition.model_dump_json(),
            }

        service = SimpleNamespace(
            sessions=self.sessions,
            _table=lambda name: name,
            _writer=AsyncMock(),
            _row=row,
            _context_fingerprint=lambda *args: "fingerprint",
            identity=SimpleNamespace(authorize_admission=AsyncMock(return_value=None)),
            connections=connections,
            settings=self.settings,
            graphs=self.graphs,
            product_drain=None,
            connect=AsyncMock(side_effect=AssertionError("No workflow or inference may start.")),
        )
        service.database = service
        return service

    async def activate(self, identity: str, definition: Definition, service, *, grant: str, instance: str):
        self.definitions[identity] = definition
        async with self.sessions.begin() as db:
            binding = Binding(
                id=identity, owner_id=OWNER, authority_version=AUTHORITY, source_revision=1,
                generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(definition),
            )
            db.add(binding)
            await db.flush()
            # The real subscription receipt, not a hand-built authority snapshot.
            events = await service.events.capture_authority(db, binding, definition)
            db.add(ExecutionContext(
                automation_id=identity, generation=1, owner_id=OWNER, authority_version=AUTHORITY,
                connection_ids=json.dumps([grant]),
                workspace_context=json.dumps({"format": CONTEXT_FORMAT, "workspace": {}, "events": events}),
                fingerprint="fingerprint",
            ))
            await service.events.capture_activation(db, binding, definition)

    async def add_binding(self, identity: str, definition: Definition) -> Binding:
        async with self.sessions.begin() as db:
            binding = Binding(
                id=identity, owner_id=OWNER, authority_version=AUTHORITY, source_revision=1,
                generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(definition),
            )
            db.add(binding)
            await db.flush()
            return binding

    async def inbox(self):
        async with self.sessions() as db:
            return list((await db.execute(text(
                "SELECT automation_id,context,status FROM automation_events ORDER BY automation_id"
            ))).mappings())

    async def test_capture_authority_names_the_declared_graph_grant(self):
        connections = FakeConnections(
            [youtrack_grant(ONE), youtrack_grant(TWO, project=PROJECT_TWO)],
            {ONE: INSTANCE_ONE, TWO: INSTANCE_TWO}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        value = youtrack_definition(PROJECT_ONE)
        binding = await self.add_binding("a" * 32, value)
        async with self.sessions.begin() as db:
            captured = await service.events.capture_authority(db, binding, value)
        self.assertEqual(captured["youtrack"], {"grant_ids": [ONE], "instances": {ONE: INSTANCE_ONE}})
        self.assertEqual(connections.selections, [[ONE]])
        self.assertNotEqual(ONE, INSTANCE_ONE)
        self.assertEqual(self.provider.requests, [])
        service.connect.assert_not_awaited()

    async def test_activation_only_admits_future_issues_and_instances_stay_separate(self):
        self.provider.rows = {
            "token-one": [issue("2-201", 2000), issue("2-200", 500)],
            "token-two": [issue("2-301", 3000, project=PROJECT_TWO)],
        }
        connections = FakeConnections(
            [youtrack_grant(ONE), youtrack_grant(TWO, project=PROJECT_TWO)],
            {ONE: INSTANCE_ONE, TWO: INSTANCE_TWO}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        await self.activate("a" * 32, youtrack_definition(PROJECT_ONE), service, grant=ONE, instance=INSTANCE_ONE)
        await self.activate(
            "b" * 32, youtrack_definition(PROJECT_TWO, connection=TWO), service, grant=TWO, instance=INSTANCE_TWO,
        )
        # A fresh activation admits nothing from the past, even after a poll.
        async with self.sessions() as db:
            cursor = await db.get(Cursor, ("a" * 32, YOUTRACK_ENGINE))
            self.assertGreater(cursor.last_message_id, 1_000_000)
        await service.events.capture_youtrack(limit=5)
        self.assertEqual(await self.inbox(), [])
        # A fixed watermark makes the two synthetic deliveries deterministic.
        async with self.sessions.begin() as db:
            for identity in ("a" * 32, "b" * 32):
                cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
                cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE
        self.provider.requests.clear()
        await service.events._poll_youtrack("a" * 32)
        await service.events._poll_youtrack("b" * 32)
        observed = {(request["token"], request["path"]) for request in self.provider.requests}
        self.assertEqual(observed, {
            ("token-one", "/api/admin/projects/0-1/issues"),
            ("token-two", "/api/admin/projects/0-2/issues"),
        })
        rows = await self.inbox()
        self.assertEqual([row["automation_id"] for row in rows], ["a" * 32, "b" * 32])
        contexts = [json.loads(row["context"]) for row in rows]
        self.assertEqual([context["verified_instance_id"] for context in contexts], [ONE, TWO])
        self.assertEqual([context["project"] for context in contexts], [PROJECT_ONE, PROJECT_TWO])
        self.assertEqual([row["status"] for row in rows], [PENDING, PENDING])
        self.assertNotIn("2-200", json.dumps(contexts))
        # The published graph keeps the grant in the entry and the tools on step 03.
        async with self.sessions() as db:
            revision = await service.database.graphs.available(db, youtrack_definition(PROJECT_ONE).graph)
        manifest = AgentGraphDefinition.model_validate_json(revision.definition)
        self.assertEqual([entry.connection_id for entry in manifest.entries], [ONE, TWO, ONE])
        self.assertEqual(
            [tool.operation for tool in manifest.node("support").tools],
            ["youtrack_issue_search", "youtrack_issue_read"],
        )
        self.assertEqual(manifest.node("billing").tools, ())
        self.assertNotIn(INSTANCE_ONE, [entry.connection_id for entry in manifest.entries])
        # A saved event resolves to its declared step only through the grant ID.
        async with self.sessions() as db:
            execution = await db.get(ExecutionContext, ("a" * 32, 1))
            events = json.loads(execution.workspace_context)["events"]
            self.assertEqual(events["youtrack"]["grant_ids"], [ONE])
            trigger = youtrack_definition(PROJECT_ONE).triggers[0].event
            _revision, resolved, target = await service.database.graphs.resolve(
                db, self.actor, "", youtrack_definition(PROJECT_ONE).graph, None,
                entry_source="event", entry_connections=tuple(events["youtrack"]["grant_ids"]),
                entry_event=trigger,
            )
            self.assertEqual((target, resolved.node(target).label), ("support", SUPPORT_LABEL))
            for forged in ((INSTANCE_ONE,), (TWO,)):
                with self.assertRaises(HTTPException) as refused:
                    await service.database.graphs.resolve(
                        db, self.actor, "", youtrack_definition(PROJECT_ONE).graph, None,
                        entry_source="event", entry_connections=forged, entry_event=trigger,
                    )
                self.assertEqual(refused.exception.status_code, 409)
        service.connect.assert_not_awaited()

    async def test_source_without_literal_filter_polls_the_whole_project(self):
        self.provider.rows = {"token-one": [
            issue("2-401", 2000), issue("2-402", 2100, summary="Unrelated", description="Nothing here"),
        ]}
        connections = FakeConnections(
            [youtrack_grant(ONE)], {ONE: INSTANCE_ONE}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        await self.activate(
            "a" * 32, youtrack_definition(PROJECT_ONE, text_filter=""), service,
            grant=ONE, instance=INSTANCE_ONE,
        )
        async with self.sessions.begin() as db:
            cursor = await db.get(Cursor, ("a" * 32, YOUTRACK_ENGINE))
            cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE
        await service.events._poll_youtrack("a" * 32)
        self.assertTrue(self.provider.requests)
        self.assertTrue(all("query" not in request["params"] for request in self.provider.requests))
        self.assertTrue(all(request["path"] == "/api/admin/projects/0-1/issues"
                            for request in self.provider.requests))
        contexts = [json.loads(row["context"]) for row in await self.inbox()]
        self.assertEqual(sorted(context["item"] for context in contexts), ["2-401", "2-402"])
        self.assertTrue(all(context["verified_instance_id"] == ONE for context in contexts))
        service.connect.assert_not_awaited()

    async def test_repeat_poll_is_duplicate_and_pause_or_revocation_stops_reads(self):
        self.provider.rows = {"token-one": [issue("2-201", 2000)]}
        connections = FakeConnections(
            [youtrack_grant(ONE)], {ONE: INSTANCE_ONE}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        await self.activate("a" * 32, youtrack_definition(PROJECT_ONE), service, grant=ONE, instance=INSTANCE_ONE)
        async with self.sessions.begin() as db:
            cursor = await db.get(Cursor, ("a" * 32, YOUTRACK_ENGINE))
            cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE
        await service.events._poll_youtrack("a" * 32)
        # Replaying the same provider snapshot never starts a second delivery.
        await service.events._poll_youtrack("a" * 32)
        self.assertEqual(len(await self.inbox()), 1)
        # A paused binding is skipped before any provider read.
        async with self.sessions.begin() as db:
            binding = await db.get(Binding, "a" * 32)
            binding.state = "paused"
        reads = len(self.provider.requests)
        await service.events._poll_youtrack("a" * 32)
        self.assertEqual(len(self.provider.requests), reads)
        # A revoked grant is refused by the same pre-read eligibility check.
        async with self.sessions.begin() as db:
            binding = await db.get(Binding, "a" * 32)
            binding.state = "active"
        connections.revoke(ONE)
        await service.events._poll_youtrack("a" * 32)
        self.assertEqual(len(self.provider.requests), reads)
        self.assertEqual(len(await self.inbox()), 1)
        # Revocation between credential release and dispatch is rechecked too.
        connections.grants = [youtrack_grant(ONE)]
        connections.after_credentials = lambda: connections.revoke(ONE)
        with self.assertRaises(PermissionError):
            await service.events._poll_youtrack("a" * 32)
        self.assertEqual(len(self.provider.requests), reads)
        service.connect.assert_not_awaited()

    async def test_foreign_project_grant_is_refused_before_any_read(self):
        await self.publish(support_graph(
            graph_id=FOREIGN_GRAPH,
            entries=(source("foreign", ONE, "0-9", "SUPPORT", "support"),),
        ))
        connections = FakeConnections(
            [youtrack_grant(ONE), youtrack_grant(TWO, project=PROJECT_TWO)],
            {ONE: INSTANCE_ONE, TWO: INSTANCE_TWO}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        foreign = youtrack_definition("0-9", graph=FOREIGN_GRAPH)
        binding = await self.add_binding("a" * 32, foreign)
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as refused:
                await service.events.capture_authority(db, binding, foreign)
        self.assertEqual(refused.exception.status_code, 409)
        self.assertIn("does not authorize", refused.exception.detail)
        # An event the graph never declares is refused instead of polled.
        undeclared = youtrack_definition("0-8")
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as absent:
                await service.events.capture_authority(db, binding, undeclared)
        self.assertEqual(absent.exception.status_code, 409)
        self.assertIn("declares no connection", absent.exception.detail)
        # More than one YouTrack source in one automation is ambiguous.
        multiple = youtrack_definition(PROJECT_ONE)
        multiple = multiple.model_copy(update={"triggers": [
            multiple.triggers[0],
            multiple.triggers[0].model_copy(update={"id": "second"}),
        ]})
        with self.assertRaises(HTTPException) as ambiguous:
            await service.events._youtrack_authority(None, OWNER, multiple)
        self.assertEqual(ambiguous.exception.status_code, 409)
        self.assertEqual(self.provider.requests, [])
        service.connect.assert_not_awaited()

    async def test_response_or_payload_from_another_project_is_not_written(self):
        # A provider row claiming another project is refused by the adapter.
        self.provider.rows = {"token-one": [issue("2-501", 2000, project="0-9")]}
        connections = FakeConnections(
            [youtrack_grant(ONE)], {ONE: INSTANCE_ONE}, CREDENTIALS,
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)
        await self.activate("a" * 32, youtrack_definition(PROJECT_ONE), service, grant=ONE, instance=INSTANCE_ONE)
        async with self.sessions.begin() as db:
            cursor = await db.get(Cursor, ("a" * 32, YOUTRACK_ENGINE))
            cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE
        await service.events._poll_youtrack("a" * 32)
        self.assertEqual(await self.inbox(), [])
        # A delivery-supplied server identity is overwritten, never trusted.
        forged = {
            "provider": "youtrack", "event": "issue.created", "item": "9-9", "project": PROJECT_ONE,
            "verified_instance_id": INSTANCE_TWO, "matched_trigger_ids": ["issues"],
        }
        async with self.sessions.begin() as db:
            row = await service._row(db, "a" * 32)
            await service.events.accept_in(db, row, "youtrack:forged:9-9", forged, instance_id=ONE)
        rows = await self.inbox()
        self.assertEqual(len(rows), 1)
        context = json.loads(rows[0]["context"])
        self.assertEqual(context["verified_instance_id"], ONE)
        self.assertNotEqual(context["verified_instance_id"], INSTANCE_TWO)
        service.connect.assert_not_awaited()


class YouTrackEventPageTests(unittest.IsolatedAsyncioTestCase):
    """``YouTrack.issue_event_page`` against a controlled HTTP response."""

    async def asyncSetUp(self):
        self.provider = ControlledYouTrack()
        patcher = patch("app.integrations.youtrack.httpx.AsyncClient", provider_client(self.provider))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.adapter = YouTrack(None)
        self.credentials = {
            "base_url": "https://youtrack.example.test", "token": "token-one", "project_ids": [PROJECT_ONE],
        }

    async def test_empty_literal_reads_every_row_of_the_scoped_project(self):
        self.provider.rows = {"token-one": [
            issue("2-601", 2000), issue("2-602", 2100, summary="Unrelated", description="No keyword"),
        ]}
        result = await self.adapter.issue_event_page(self.credentials, PROJECT_ONE, "", 0, 100)
        self.assertEqual(len(self.provider.requests), 1)
        request = self.provider.requests[0]
        self.assertEqual((request["method"], request["path"]),
                         ("GET", "/api/admin/projects/0-1/issues"))
        self.assertEqual(request["params"]["fields"], ISSUE_FIELDS)
        self.assertEqual((request["params"]["$skip"], request["params"]["$top"]), ("0", "100"))
        self.assertNotIn("query", request["params"])
        self.assertEqual([item["id"] for item in result["items"]], ["2-601", "2-602"])
        self.assertEqual(result["scanned"], 2)
        self.assertEqual(result["next_arguments"], {"skip": 2})
        self.assertEqual(result["base_url"], "https://youtrack.example.test")
        # The continuation reads the next offset and an empty page ends it.
        following = await self.adapter.issue_event_page(
            self.credentials, PROJECT_ONE, "", result["next_arguments"]["skip"], 100,
        )
        self.assertEqual(following["items"], [])
        self.assertIsNone(following["next_arguments"])

    async def test_literal_filter_scans_summary_and_description(self):
        self.provider.rows = {"token-one": [
            issue("2-701", 2000, summary="SUPPORT request"),
            issue("2-702", 2100, summary="Other", description="SUPPORT details"),
            issue("2-703", 2200, summary="Unrelated", description="No keyword"),
        ]}
        result = await self.adapter.issue_event_page(self.credentials, PROJECT_ONE, "support", 0, 100)
        self.assertEqual([item["id"] for item in result["items"]], ["2-701", "2-702"])
        self.assertEqual(result["scanned"], 3)

    async def test_a_foreign_project_is_refused_without_a_request(self):
        with self.assertRaises(ConnectorError) as refused:
            await self.adapter.issue_event_page(self.credentials, "0-9", "", 0, 100)
        self.assertEqual(refused.exception.code, "project_out_of_scope")
        self.assertIs(refused.exception.dispatched, False)
        self.assertEqual(self.provider.requests, [])

    async def test_a_row_from_another_project_is_refused(self):
        self.provider.rows = {"token-one": [issue("2-801", 2000, project="0-9")]}
        with self.assertRaises(ConnectorError) as refused:
            await self.adapter.issue_event_page(self.credentials, PROJECT_ONE, "", 0, 100)
        self.assertEqual(refused.exception.code, "project_out_of_scope")
        self.assertEqual(len(self.provider.requests), 1)
