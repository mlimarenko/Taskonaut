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
    def test_github_check_run_example_obeys_shared_event_filters(self):
        trigger = EventTrigger(
            provider="github", event="check_run.completed", repository="example/project", repository_id=1,
            action="completed", branch="release", status="completed", conclusion="failure",
            sender_type="bot", text_contains="failed", text_starts_with="Build FAILED",
        )
        payload = example(trigger)
        self.assertEqual(payload, {
            "action": "completed", "repository": {"id": 1, "full_name": "example/project"},
            "sender": {"type": "Bot"}, "check_run": {
                "id": 123, "name": "Tests", "status": "completed", "conclusion": "failure",
                "check_suite": {"head_branch": "release"}, "output": {"summary": "Build FAILED"},
            },
        })
        context = normalize(trigger, payload, event_header="check_run")
        self.assertIsNotNone(context)
        expected = {
            "provider": "github", "event": "check_run.completed", "action": "completed", "item": "1:123",
            "title": "Tests", "body": "Build FAILED", "url": "", "status": "completed",
            "conclusion": "failure", "branch": "release", "repository_id": 1,
            "repository": "example/project", "sha": "",
        }
        self.assertEqual({k: context[k] for k in expected}, expected)
        self.assertEqual(context["state"], "completed")
        self.assertEqual(context["labels"], [])
        for name, value in {
            "event": "check_run.requested", "action": "requested", "branch": "main", "status": "queued",
            "conclusion": "success", "sender_type": "human", "text_contains": "passed", "text_starts_with": "Tests",
        }.items():
            with self.subTest(filter=name):
                other = EventTrigger.model_validate(trigger.model_dump() | {name: value})
                self.assertIsNone(normalize(other, payload, event_header="check_run"))
        self.assertIsNone(normalize(
            trigger, payload | {"repository": payload["repository"] | {"id": True}}, event_header="check_run",
        ))

    def test_jira_label_must_be_added_not_merely_present(self):
        trigger = EventTrigger(provider="jira", event="issue.labeled", project="PROJ", label="triage")
        payload = example(trigger)
        fields = payload["issue"]["fields"] | {"labels": ["triage", "other"]}
        payload = payload | {"issue": payload["issue"] | {"fields": fields}}
        for before, after, expected in (
            ("other", "other triage", "issue.labeled"),
            ("triage", "triage other", None),
            ("triage other", "triage other", None),
            ("triage other retired", "triage other", None),
        ):
            with self.subTest(before=before, after=after):
                change = {"field": "labels", "fromString": before, "toString": after}
                context = normalize(trigger, payload | {"changelog": {"items": [change]}})
                if expected is None:
                    self.assertIsNone(context)
                else:
                    assert context is not None
                    self.assertEqual((context["event"], context["item"]), (expected, "PROJ-123"))

    def test_jira_update_classifies_only_matching_transitions(self):
        for event, changes, rejected in (
            ("issue.status_changed", {"field": "status", "fromString": "Todo", "toString": "In Progress"},
             {"fromString": "In Progress"}),
            ("issue.assigned", {"field": "assignee", "fromString": "Former user", "toString": "Example user",
                                "to": "user-id"}, {"to": None}),
        ):
            with self.subTest(event=event):
                trigger = EventTrigger(provider="jira", event=event, project="PROJ")
                payload = example(trigger)
                unrelated = {"field": "labels", "fromString": "", "toString": "triage"}
                context = normalize(trigger, payload | {"changelog": {"items": [unrelated, changes]}})
                assert context is not None
                self.assertEqual((context["event"], context["status"]), (event, "In Progress"))
                for change in (unrelated, changes | rejected):
                    self.assertIsNone(normalize(trigger, payload | {"changelog": {"items": [change]}}))
                self.assertIsNone(normalize(trigger, payload | {"webhookEvent": "comment_updated"}))

    def test_jira_comment_hooks_keep_comment_body_and_event(self):
        for event in ("comment.created", "comment.updated"):
            with self.subTest(event=event):
                trigger = EventTrigger(provider="jira", event=event, text_starts_with="Please review")
                payload = example(trigger)
                context = normalize(trigger, payload)
                assert context is not None
                self.assertEqual((context["event"], context["body"]), (event, "Please review"))
                self.assertIsNone(normalize(trigger, payload | {"webhookEvent": "jira:issue_updated"}))

    def test_linear_issue_creation_requires_create_action(self):
        trigger = EventTrigger(provider="linear", event="issue.created", team_id=SUPPORT)
        payload = example(trigger)
        context = normalize(trigger, payload)
        assert context is not None
        self.assertEqual((context["event"], context["item"]), ("issue.created", "TEAM-123"))
        self.assertIsNone(normalize(trigger, payload | {"action": "update"}))
        self.assertIsNone(normalize(trigger, payload | {"data": payload["data"] | {"teamId": OTHER}}))

    def test_linear_label_requires_previous_labels_and_a_new_matching_label(self):
        trigger = EventTrigger(provider="linear", event="issue.labeled", team_id=SUPPORT, label_id=OTHER)
        payload = example(trigger)
        foreign_label = "a02bda96-2b11-4af0-94ab-f789fa2994ab"
        payload["data"]["labelIds"] = [OTHER, foreign_label]
        for previous, expected in (
            ({"labelIds": [foreign_label]}, "issue.labeled"),
            ({"labelIds": [OTHER]}, None),
            ({"labelIds": [OTHER, foreign_label]}, None),
            ({}, None),
        ):
            with self.subTest(previous=previous):
                context = normalize(trigger, payload | {"updatedFrom": previous})
                if expected is None:
                    self.assertIsNone(context)
                else:
                    assert context is not None
                    self.assertEqual(context["event"], expected)

    def test_linear_update_requires_requested_field_to_change(self):
        for event, field in (
            ("issue.assigned", "assigneeId"), ("issue.status_changed", "stateId"),
            ("issue.priority_changed", "priority"), ("issue.moved", "teamId"),
        ):
            with self.subTest(event=event):
                trigger = EventTrigger(provider="linear", event=event, team_id=SUPPORT)
                payload = example(trigger)
                context = normalize(trigger, payload)
                assert context is not None
                self.assertEqual((context["event"], context["status"]), (event, "state-new"))
                self.assertIsNone(normalize(trigger, payload | {"updatedFrom": {}}))
                self.assertIsNone(normalize(trigger, payload | {"updatedFrom": {field: payload["data"][field]}}))
                if field == "assigneeId":
                    for assignee in (None, ""):
                        unassigned = payload["data"] | {field: assignee}
                        self.assertIsNone(normalize(trigger, payload | {
                            "data": unassigned, "updatedFrom": {field: payload["data"][field]},
                        }))

    def test_slack_thread_reply_requires_opt_in_and_matching_text(self):
        for include_replies in (False, True):
            with self.subTest(include_replies=include_replies):
                trigger = EventTrigger(
                    provider="slack", event="message.posted", channel_id="C12345678",
                    text_contains="investigate", include_thread_replies=include_replies,
                )
                payload = example(trigger)
                message = payload["event"]
                self.assertIsNotNone(normalize(trigger, payload))
                reply = message | {"thread_ts": "1234567889.123456"}
                context = normalize(trigger, {"event": reply})
                if include_replies:
                    assert context is not None
                    self.assertEqual((context["event"], context["message_ts"], context["body"]),
                                     ("message.posted", message["ts"], message["text"]))
                else:
                    self.assertIsNone(context)
                self.assertIsNone(normalize(trigger, {"event": reply | {"text": "Unrelated"}}))

    def test_slack_reaction_matches_emoji_and_message_not_text(self):
        trigger = EventTrigger(provider="slack", event="reaction.added", channel_id="C12345678", reaction="eyes")
        payload = example(trigger)
        reaction = payload["event"]
        context = normalize(trigger, payload)
        assert context is not None
        self.assertEqual((context["event"], context["item"], context["body"]), (
            "reaction.added", "C12345678:1234567890.123456", "Reaction :eyes: added to this Slack message.",
        ))
        self.assertIsNone(normalize(trigger, {"event": reaction | {"reaction": "wave"}}))
        self.assertIsNone(normalize(trigger, {"event": reaction | {"item": reaction["item"] | {"type": "file"}}}))
        message_trigger = EventTrigger(provider="slack", event="message.posted", channel_id=trigger.channel_id)
        self.assertIsNone(normalize(trigger, example(message_trigger)))
        for field in ("text_contains", "text_starts_with"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValidationError, "Reaction events support channel and emoji filters"):
                    EventTrigger.model_validate(trigger.model_dump() | {field: "Reaction"})
                # Even if model validation is bypassed, the synthetic body is not message text.
                self.assertIsNone(normalize(trigger.model_copy(update={field: "Reaction"}), payload))

    def test_pylon_tag_added_supports_optional_label_filter(self):
        trigger = EventTrigger(provider="pylon", event="issue.tag_added", label="triage")
        unfiltered = EventTrigger(provider="pylon", event="issue.tag_added")
        payload = example(trigger)
        context = normalize(trigger, payload)
        assert context is not None
        self.assertEqual((context["event"], context["item"], context["status"]),
                         ("issue.tag_added", "issue-123", "open"))
        issue = payload["data"] | {"tags": [{"name": "other"}]}
        aliased = {"event_type": "issue_tag_added", "data": {"issue": issue}}
        aliased_context = normalize(unfiltered, aliased)
        assert aliased_context is not None
        self.assertEqual(aliased_context["labels"], ["other"])
        self.assertEqual(
            {k: v for k, v in aliased_context.items() if k != "labels"},
            {k: v for k, v in context.items() if k != "labels"},
        )
        self.assertIsNone(normalize(trigger, aliased))
        tagged_context = normalize(trigger, aliased | {"tag": "triage"})
        assert tagged_context is not None
        self.assertEqual(tagged_context["labels"], ["other"])
        self.assertEqual(
            {k: v for k, v in tagged_context.items() if k != "labels"},
            {k: v for k, v in context.items() if k != "labels"},
        )
        self.assertIsNone(normalize(unfiltered, aliased | {"event_type": "issue_created"}))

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
