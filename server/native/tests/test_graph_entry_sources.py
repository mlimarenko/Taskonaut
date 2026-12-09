"""A published revision declares which exact source may start which step.

One graph admits the dialog at ``01``, a YouTrack-style instance ``SUPPORT``
event at ``03`` and a cron schedule at ``02``. No API run, sibling connection,
payload field or stored chat model may reach ``03``; the immutable revision and
the admitted entry both stay verifiable.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.automation_definitions import Timing
from app.automation_sources import EventTrigger, example, normalize
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphEntry,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDefault,
    AgentGraphPublication,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.contracts import ExecutionContext
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_automation_events import ProductAutomationEvents
from taskonaut.product_runs import ProductRunCreate
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore

CHAT_MODEL = "entry-chat-model"
OVERRIDE_MODEL = "entry-override-model"
SUPPORT_MODEL = "entry-support-model"
SUPPORT = "0b3f1c52-6f1d-4f0a-9d4e-2a1a7c5e8d90"
OTHER = "1c4e2d63-7a2e-4f1b-8e5f-3b2b8d6f9ea1"
TIMING = {"frequency": "cron", "cron": "0 9 * * 1-5", "timezone": "UTC"}
OTHER_TIMING = {"frequency": "cron", "cron": "30 18 * * *", "timezone": "UTC"}
EVENT = {
    "provider": "pagerduty", "event": "incident.triggered",
    "service_id": "PSUPPORT", "urgency": "high",
}
OTHER_EVENT = {**EVENT, "urgency": "low"}
SCHEDULE = Timing.model_validate(TIMING)
OTHER_SCHEDULE = Timing.model_validate(OTHER_TIMING)
SUPPORT_EVENT = EventTrigger.model_validate(EVENT)
LOW_EVENT = EventTrigger.model_validate(OTHER_EVENT)


def node(identity, label, model):
    return AgentNode(
        id=identity, label=label, outcomes=("done",), selection=ModelSelection(model=model),
        instructions=f"Handle {label}.",
    )


def declared(*entries, allow_override=False):
    first, middle, support = (
        node("first", "01", CHAT_MODEL), node("second", "02", CHAT_MODEL), node("support", "03", SUPPORT_MODEL),
    )
    return AgentGraphDefinition(
        id="support", name="Support",
        entry_node_id="first",
        allow_entry_override=allow_override,
        entries=tuple(entries),
        nodes=(first, middle, support),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"),
            AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
            AgentEdge(id="support-done", source_node_id="support", on_outcome="done", target_node_id=None),
        ),
    )


def same_node_graph():
    """The API declaration targets the dialog node itself."""
    first, second = node("first", "01", CHAT_MODEL), node("second", "02", CHAT_MODEL)
    return AgentGraphDefinition(
        id="same-node", name="Same node", entry_node_id="first",
        allow_entry_override=True,
        entries=(GraphEntry.model_validate({
            "id": "call", "kind": "api", "target_node_id": "first",
        }),),
        nodes=(first, second),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"),
            AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
        ),
    )


def serial_graph():
    """A historical revision: every node is reachable from the dialog entry."""
    first, second = node("first", "01", CHAT_MODEL), node("second", "02", CHAT_MODEL)
    return AgentGraphDefinition(
        id="serial", name="Serial", entry_node_id="first",
        nodes=(first, second),
        edges=(
            AgentEdge(id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"),
            AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
        ),
    )


def support_entry(**overrides):
    return GraphEntry.model_validate({
        "id": "support", "kind": "event", "target_node_id": "support",
        "connection_id": SUPPORT, "event": EVENT, **overrides,
    })


def cron_entry(**overrides):
    return GraphEntry.model_validate({
        "id": "cron", "kind": "schedule", "target_node_id": "second",
        "schedule": TIMING, **overrides,
    })


class EntryContractTests(unittest.TestCase):
    def test_generic_mapping_projects_a_different_payload_shape_without_code_changes(self):
        source = EventTrigger.model_validate({
            "provider": "webhook", "event": "ready",
            "webhook_mapping": {
                "event_path": ["status"], "resource_path": ["number"], "version_path": ["sequence"],
                "inputs": [{"name": "ticket", "path": ["number"], "type": "integer"}],
            },
        })
        payload = example(source)
        self.assertEqual(normalize(source, payload | {"connection_id": SUPPORT}), {
            "provider": "webhook", "event": "ready", "resource": 1, "version": "rev-1", "inputs": {"ticket": 1},
        })
        self.assertIsNone(normalize(source, payload | {"status": "draft"}))

    def test_a_source_branch_may_be_independent_of_the_dialog_entry(self):
        definition = declared(cron_entry(), support_entry())
        # ``03`` is reachable only from its own declared source; ``02`` from both.
        self.assertEqual(definition.entries[1].connection_id, SUPPORT)
        with self.assertRaises(ValidationError):
            declared(support_entry(connection_id="conn-1"))
        with self.assertRaises(ValidationError):
            declared(cron_entry(schedule=None))
        with self.assertRaises(ValidationError):
            declared(support_entry(target_node_id="missing"))

    def test_each_enabled_source_is_declared_once(self):
        declared(cron_entry(), support_entry())
        with self.assertRaises(ValidationError):
            declared(cron_entry(), cron_entry(id="again"), support_entry())
        with self.assertRaises(ValidationError):
            declared(cron_entry(), support_entry(), support_entry(id="again"))
        # The same connection may serve a different authenticated event.
        declared(cron_entry(), support_entry(), support_entry(id="low", event=LOW_EVENT))


class EntrySourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-entry-sources-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=SUPPORT_MODEL,
            model_routes=[
                InferenceRoute(alias=model, model=model, transport="litellm")
                for model in (CHAT_MODEL, OVERRIDE_MODEL, SUPPORT_MODEL)
            ],
        )
        self.settings.provision_models((CHAT_MODEL, OVERRIDE_MODEL, SUPPORT_MODEL))
        self.database = Database(self.settings, self.security)
        self.graphs = self.database.graphs
        self.objects = ObjectStore(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin", enabled=True, auth_version=1))
        async with self.database.sessions.begin() as db:
            db.add(Session(id="session", owner_id="actor", model=SUPPORT_MODEL,
                           visibility="private", surface="web", status="running"))
        self.addAsyncCleanup(self.database.engine.dispose)
        self.publication = await self.publish(declared(
            cron_entry(), support_entry(), allow_override=True,
        ))

    async def publish(self, definition):
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await self.graphs.save(definition, 0, actor, transaction=db)
            return await self.graphs.publish(definition.id, draft.version, actor, transaction=db)

    async def resolve(self, *, source="chat", connections=(), schedule=None, event=None,
                      selection=None):
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            return await self.graphs.resolve(
                db, actor, "session", self.publication.graph, selection,
                entry_source=source, entry_connections=connections,
                entry_schedule=schedule, entry_event=event,
            )

    async def test_only_the_declared_source_reaches_its_step(self):
        _revision, manifest, target = await self.resolve()
        self.assertEqual((target, manifest.entry_node_id), ("first", "first"))

        _revision, _manifest, target = await self.resolve(source="schedule", schedule=SCHEDULE)
        self.assertEqual(target, "second")
        with self.assertRaises(Exception) as wrong_timing:
            await self.resolve(source="schedule", schedule=OTHER_SCHEDULE)
        self.assertEqual(wrong_timing.exception.status_code, 409)
        with self.assertRaises(Exception) as no_timing:
            await self.resolve(source="schedule")
        self.assertEqual(no_timing.exception.status_code, 409)

        _revision, _manifest, target = await self.resolve(
            source="event", connections=(SUPPORT,), event=SUPPORT_EVENT,
        )
        self.assertEqual(target, "support")
        # A sibling account of the same provider is not the sender.
        with self.assertRaises(Exception) as sibling:
            await self.resolve(source="event", connections=(OTHER,), event=SUPPORT_EVENT)
        self.assertEqual(sibling.exception.status_code, 409)
        # Neither is the full execution grant list, nor an unverified event.
        with self.assertRaises(Exception) as unverified:
            await self.resolve(source="event", connections=(SUPPORT, OTHER), event=SUPPORT_EVENT)
        self.assertEqual(unverified.exception.status_code, 409)
        with self.assertRaises(Exception) as no_identity:
            await self.resolve(source="event", connections=(), event=SUPPORT_EVENT)
        self.assertEqual(no_identity.exception.status_code, 409)
        with self.assertRaises(Exception) as other_event:
            await self.resolve(source="event", connections=(SUPPORT,), event=LOW_EVENT)
        self.assertEqual(other_event.exception.status_code, 409)
        # API and cron cannot borrow the event step.
        with self.assertRaises(Exception) as api:
            await self.resolve(source="api")
        self.assertEqual(api.exception.status_code, 409)

    async def test_admission_pins_the_published_revision_and_starts_at_03(self):
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            turn = Turn(
                id="root", session_id="session", actor_id="actor", model=SUPPORT_MODEL,
                status="queued", request_key="root", request_fingerprint="root",
                prompt=self.security.seal("Support incident"), workflow_id="turn-root",
                connections="[]",
            )
            db.add(turn)
            await db.flush()
            revision, manifest, target = await self.graphs.resolve(
                db, actor, "session", self.publication.graph, None,
                entry_source="event", entry_connections=(SUPPORT,), entry_event=SUPPORT_EVENT,
            )
            self.assertEqual(target, "support")
            await self.graphs.admit(
                db, turn, revision, manifest, entry_node_id=target,
                context=ExecutionContext("private", "web"),
            )
            await db.flush()
            admission = await db.get(AgentGraphAdmission, "root")
            run = await db.get(AgentGraphRun, "root")
            visits = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == "root",
            ).order_by(AgentGraphVisit.ordinal))).all())
            stored = await db.get(AgentGraphPublication, "support")
            binding, _ = await self.graphs.binding(db, "root")

        self.assertEqual(json.loads(admission.manifest)["entry_node_id"], "first")
        self.assertEqual([entry["id"] for entry in json.loads(admission.manifest)["entries"]],
                         ["cron", "support"])
        self.assertEqual((run.node_id, run.visit), ("support", 1))
        self.assertEqual([visit.node_id for visit in visits], ["support"])
        self.assertEqual((binding.node_id, binding.visit), ("support", 1))
        assert binding.selection is not None
        self.assertEqual(binding.selection.model, SUPPORT_MODEL)
        # The immutable publication keeps its own bytes and the dialog entry.
        self.assertEqual(stored.definition, self.publication.definition.model_dump_json())
        self.assertEqual(stored.digest, self.publication.digest)
        async with self.database.sessions() as db:
            _admission, reloaded, _routes = await self.graphs.definition_for(db, "root")
            self.assertEqual(reloaded.entry_node_id, "first")
            self.assertEqual(reloaded.record_model(SUPPORT_MODEL, "support"), SUPPORT_MODEL)
            frontier = await self.graphs.frontier("root", self.objects)
        self.assertEqual(frontier.status, "serial")

        # The run advanced to its second step; the receipt still names the
        # first admitted visit, not the current cursor.
        async with self.database.sessions.begin() as db:
            await self.graphs._new_visit(db, "root", "second", 2)
            current = await db.get(AgentGraphRun, "root")
            current.node_id, current.visit = "second", 2
            await db.flush()
            receipt = await self.graphs.launch(db, "root")
        self.assertEqual(receipt.entry_node_id, "support")
        assert receipt.entry_selection is not None
        self.assertEqual(receipt.entry_selection.model, SUPPORT_MODEL)

    async def test_a_stored_chat_override_never_follows_an_external_target(self):
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(
                id="session:session", graph_id="support", revision=1,
                selection=ModelSelection(model=OVERRIDE_MODEL).model_dump_json(),
            ))
        _revision, manifest, target = await self.resolve()
        self.assertEqual(target, "first")
        dialog = manifest.node("first")
        self.assertEqual(dialog.selection.model, OVERRIDE_MODEL)

        _revision, manifest, target = await self.resolve(
            source="event", connections=(SUPPORT,), event=SUPPORT_EVENT,
        )
        self.assertEqual(target, "support")
        self.assertEqual(manifest.node("support").selection.model, SUPPORT_MODEL)
        self.assertEqual(manifest.node("first").selection.model, CHAT_MODEL)
        # An explicit model choice cannot be carried into an external start.
        with self.assertRaises(Exception) as refused:
            await self.resolve(
                source="event", connections=(SUPPORT,), event=SUPPORT_EVENT,
                selection=ModelSelection(model=OVERRIDE_MODEL),
            )
        self.assertEqual(refused.exception.status_code, 422)

    async def test_an_external_entry_at_the_dialog_node_keeps_its_published_model(self):
        publication = await self.publish(same_node_graph())
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(
                id="session:session", graph_id="same-node", revision=1,
                selection=ModelSelection(model=OVERRIDE_MODEL).model_dump_json(),
            ))
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            external = await self.graphs.resolve(
                db, actor, "session", publication.graph, None, entry_source="api",
            )
            dialog = await self.graphs.resolve(db, actor, "session", publication.graph, None)
        _revision, manifest, target = external
        self.assertEqual(target, "first")
        self.assertEqual(manifest.node("first").selection.model, CHAT_MODEL)
        _revision, manifest, target = dialog
        self.assertEqual(target, "first")
        self.assertEqual(manifest.node("first").selection.model, OVERRIDE_MODEL)
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            with self.assertRaises(Exception) as refused:
                await self.graphs.resolve(
                    db, actor, "session", publication.graph,
                    ModelSelection(model=OVERRIDE_MODEL), entry_source="api",
                )
        self.assertEqual(refused.exception.status_code, 422)

    async def test_a_revoked_saved_model_is_refused_not_replaced(self):
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(
                id="session:session", graph_id="support", revision=1,
                selection=ModelSelection(model="removed-model").model_dump_json(),
            ))
        with self.assertRaises(Exception) as revoked:
            await self.resolve()
        self.assertEqual(revoked.exception.status_code, 409)
        # GET still hides the unusable stored choice instead of showing it.
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            reference, selection, pinned = await self.graphs.selected_entry(db, actor, "session")
        self.assertEqual(reference.id, "support")
        self.assertIsNone(selection)
        self.assertIsNone(pinned)

    async def test_old_serial_automation_keeps_the_default_entry(self):
        historical = await self.publish(serial_graph())
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            for source, extra in (
                ("schedule", {"entry_schedule": SCHEDULE}),
                ("event", {"entry_connections": (OTHER,), "entry_event": SUPPORT_EVENT}),
            ):
                _revision, manifest, target = await self.graphs.resolve(
                    db, actor, "", historical.graph, None, entry_source=source, **extra,
                )
                self.assertEqual(target, "first")
                self.assertEqual(manifest.entry_node_id, "first")

    def test_api_payload_cannot_name_an_entry(self):
        from taskonaut.contracts import NewMessage

        for model in (ProductRunCreate, NewMessage):
            with self.subTest(model=model.__name__), self.assertRaises(ValidationError):
                model.model_validate({
                    "session_id": "session", "request_key": "key", "prompt": "hello",
                    "graph": {"id": "support", "revision": 1}, "entry_node_id": "support",
                })


class SlackInstanceTests(unittest.IsolatedAsyncioTestCase):
    """The verified installation, not the grant list, names the event source."""

    async def asyncSetUp(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from taskonaut.models import Base
        from taskonaut.product_automation_definition import Definition
        from taskonaut.product_automation_models import ProductAutomationBinding as Binding

        assert Binding.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            for identity in ("a" * 32, "b" * 32):
                db.add(Binding(
                    id=identity, owner_id="owner", authority_version="c" * 64, source_revision=1,
                    generation=1, state="active", sync_state="ready", definition_digest="d" * 64,
                ))
        self.definition = Definition.model_validate({
            "name": "Review cycle", "prompt": "Review the pending change.",
            "triggers": [{"id": "slack", "event": {
                "provider": "slack", "event": "message.posted", "channel_id": "C1234567890",
            }}],
            "graph": {"id": "review", "revision": 1}, "harness": "pydantic-v1",
        })
        self.service = SimpleNamespace(
            database=SimpleNamespace(sessions=self.sessions),
            _writer=AsyncMock(),
            _row=AsyncMock(side_effect=lambda _db, identity: {
                "id": identity, "owner_id": "owner", "revision": 1, "paused": False,
                "definition": self.definition.model_dump_json(),
            }),
        )
        self.events = ProductAutomationEvents(self.service)

    async def test_the_verified_installation_selects_its_own_grant(self):
        payload = {
            "type": "event_callback", "event_id": "Ev123456", "team_id": "T1",
            "event": {"type": "message", "channel": "C1234567890", "text": "hi",
                      "ts": "1234567890.123456", "user": "U12345678"},
        }
        installations = [
            {"grant_id": SUPPORT, "team_id": "T1", "authority": "app-support"},
            {"grant_id": OTHER, "team_id": "T1", "authority": "app-other"},
        ]
        calls: list[tuple[str, str | None]] = []

        async def record(_db, row, _delivery, _context, *, instance_id=None):
            calls.append((row["id"], instance_id))
            return "accepted"

        accept = AsyncMock(side_effect=record)
        with (
            patch.object(self.events, "_saved_installations", AsyncMock(return_value=installations)),
            patch.object(self.events, "accept_in", accept),
            patch("taskonaut.product_automations._definition",
                  lambda row: self.definition),
        ):
            accepted = await self.events.receive_verified(payload, authority="app-support")
            self.assertEqual(accepted, {"status": "accepted"})
            # Only the exact team+installation names its own grant.
            self.assertIn(("a" * 32, SUPPORT), calls)
            self.assertIn(("b" * 32, SUPPORT), calls)
            calls.clear()
            await self.events.receive_verified(payload, authority="app-other")
            self.assertTrue(calls and all(instance == OTHER for _row, instance in calls))
            calls.clear()
            self.assertEqual(
                await self.events.receive_verified(payload, authority="app-unknown"),
                {"status": "ignored"},
            )
            self.assertEqual(calls, [])


if __name__ == "__main__":  # pragma: no cover - unittest discovery entrypoint
    unittest.main()
