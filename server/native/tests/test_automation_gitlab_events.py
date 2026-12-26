import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.automation_sources import EVENT_CHOICES, EventTrigger, TriggerFilters, example
from app.integrations.events import gitlab_extract
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import Grant
from taskonaut.models import Base
from taskonaut.product_automation_context_models import ProductAutomationExecutionContext as ExecutionContext
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import CONTEXT_FORMAT, PENDING, ProductAutomationEvents
from taskonaut.product_automation_models import ProductAutomationBinding as Binding
from taskonaut.product_automations import definition_digest, routes
from taskonaut.product_config import CORE_IDENTITY

AUTOMATION = "a" * 32
OWNER = "owner"
AUTHORITY = "b" * 64
GRANT = "11111111-1111-4111-8111-111111111111"
INSTANCE = "22222222-2222-4222-8222-222222222222"
ENDPOINT = "https://gitlab.example.test"
RECEIVER_CREDENTIAL = "synthetic-webhook-fixture"
EVENT = EventTrigger(
    provider="gitlab", event="note.merge_request", repository="org/app", repository_id=17, mention="@review-agent",
)


def definition(trigger=EVENT):
    return Definition(
        name="Review request", prompt="Use the pinned review policy.",
        triggers=[{"id": "request", "event": trigger}],
        graph={"id": "review", "revision": 2}, harness=CORE_IDENTITY,
    )


def delivery(payload, credential=RECEIVER_CREDENTIAL):
    body = json.dumps(payload).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "headers": [(b"x-gitlab-token", credential.encode())]}, receive)


class GitLabEventMatchingTests(unittest.TestCase):
    def test_merge_request_matches_both_branches_on_the_verified_project(self):
        trigger = EventTrigger(
            provider="gitlab", event="merge_request", action="open", repository="org/app", repository_id=17,
            filters=TriggerFilters(branches=("feature/*",), target_branches=("main", "release/*")),
        )
        source = definition(trigger)
        payload = example(trigger, endpoint=ENDPOINT)
        del payload["ref"]
        mr = payload["object_attributes"]
        mr["source_branch"] = "feature/invoice"
        for target in ("main", "refs/heads/release/3", "develop", ""):
            mr["target_branch"] = target
            context = ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT)
            self.assertEqual(context is not None, target in {"main", "refs/heads/release/3"})
        mr["target_branch"] = "main"
        self.assertIsNone(ProductAutomationEvents.match(source, "gitlab", payload, endpoint="https://other.example"))
        mr["source_branch"] = "unrelated"
        self.assertIsNone(ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT))

    def test_graph_editor_offers_gitlab_connector_events(self):
        service = SimpleNamespace(
            events=None,
            identity=SimpleNamespace(authenticate=AsyncMock(return_value=SimpleNamespace(grant=OWNER))),
            listing=AsyncMock(return_value={
                "automations": [], "next_offset": None, "source": "canonical_product", "migration": "opt_in",
                "event_choices": EVENT_CHOICES, "capabilities": {"create": True, "read": True},
            }),
        )
        app = FastAPI()
        app.include_router(routes(service))
        with TestClient(app) as client:
            response = client.get("/api/product/automations?instance_events=true")
        self.assertEqual(response.status_code, 200)
        choices = response.json()["event_choices"]
        self.assertEqual({event for event, _label in choices["gitlab"]} & {
            "merge_request", "note.merge_request",
        }, {"merge_request", "note.merge_request"})
        self.assertIn("youtrack", choices)
        self.assertNotIn("webhook", choices)

    def test_only_exact_mentions_in_new_open_mr_comments(self):
        source = definition()
        for content, expected in {
            "Please @review-agent.": True,
            "Please (@REVIEW-AGENT) check this.": True,
            "Please **@review-agent**:\n\n```\nexample\n```": True,
            "@review-agent-extra please": False,
            "@review-agent.foo please": False,
            "mail@review-agent": False,
            r"\@review-agent is not a request": False,
            "Yesterday I used `@review-agent`.": False,
            "Old comment:\n\n> please @review-agent": False,
            "```\n@review-agent\n```": False,
            "See [@review-agent](https://example.test/).": False,
        }.items():
            with self.subTest(content=content):
                payload = example(EVENT, endpoint=ENDPOINT)
                payload["object_attributes"]["note"] = content
                context = ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT)
                self.assertEqual(context is not None, expected)
        for field, value in (("action", "update"), ("system", True), ("noteable_id", 9)):
            payload = example(EVENT, endpoint=ENDPOINT)
            payload["object_attributes"][field] = value
            self.assertIsNone(ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT))
        for key, value in (("state", "closed"), ("target_project_id", 18), ("iid", True)):
            payload = example(EVENT, endpoint=ENDPOINT)
            payload["merge_request"][key] = value
            self.assertIsNone(ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT))
        payload = example(EVENT, endpoint=ENDPOINT)
        payload["user"]["username"] = "Review-Agent"
        self.assertIsNone(ProductAutomationEvents.match(source, "gitlab", payload, endpoint=ENDPOINT))

    def test_mr_and_comments_project_exact_candidate(self):
        for event, action in (("merge_request", "open"), ("note.merge_request", "create")):
            trigger = EventTrigger(
                provider="gitlab", event=event, repository="org/app", repository_id=17, action=action,
            )
            payload = example(trigger, endpoint=ENDPOINT)
            context = ProductAutomationEvents.match(definition(trigger), "gitlab", payload, endpoint=ENDPOINT)
            self.assertEqual(
                (context["event"], context["action"], context["repository_id"], context["mr_id"], context["iid"], context["sha"]),
                (event, action, 17, 42, 7, "a" * 40),
            )
            self.assertEqual(context["item"], "org/app:7")
            self.assertEqual(context["url"].split("#")[0], ENDPOINT + "/org/app/-/merge_requests/7")
        mr_mention = EventTrigger(provider="gitlab", event="merge_request", repository="org/app", repository_id=17, mention="@review-agent")
        mr_payload = example(mr_mention, endpoint=ENDPOINT)
        mr_payload["object_attributes"]["description"] = "Please @review-agent review this MR"
        self.assertEqual(ProductAutomationEvents.match(definition(mr_mention), "gitlab", mr_payload, endpoint=ENDPOINT)["mention"], "@review-agent")
        with self.assertRaises(ValidationError):
            EventTrigger(provider="gitlab", event="merge_request", repository="org/app", mention="invalid-handle")
        self.assertNotIn("mention", EventTrigger(provider="session", event="message.posted").model_dump())

    def test_gitlab_extract_and_universal_filters(self):
        trigger = EventTrigger(
            provider="gitlab",
            event="merge_request",
            repository="org/app",
            repository_id=17,
            filters=TriggerFilters(labels_any=("security",), branches=("feat/*",), exclude_authors=("renovate",)),
        )
        payload = example(trigger, endpoint=ENDPOINT)
        payload["ref"] = "refs/heads/feat/auth"
        payload["object_attributes"]["source_branch"] = "feat/auth"
        payload["object_attributes"]["target_branch"] = "main"
        payload["labels"] = [{"title": "Security"}]
        event = gitlab_extract(trigger, payload)
        self.assertIsNotNone(event)
        self.assertEqual(event.labels, ("Security",))
        self.assertEqual(event.ref.target_branch, "main")
        self.assertIsNotNone(ProductAutomationEvents.match(definition(trigger), "gitlab", payload, endpoint=ENDPOINT))
        payload["user"]["username"] = "renovate"
        self.assertIsNone(ProductAutomationEvents.match(definition(trigger), "gitlab", payload, endpoint=ENDPOINT))


class GitLabConnectedReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE TABLE automation_events (occurrence TEXT PRIMARY KEY, automation_id TEXT, "
                "revision INTEGER, context TEXT, status TEXT, detail TEXT, received_at TEXT, expires_at TEXT)"
            ))
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.definition = definition()
        self.entry = SimpleNamespace(enabled=True, kind="event", event=EVENT, connection_id=GRANT, target_node_id="review")
        self.manifest = SimpleNamespace(entries=(self.entry,), entry_node_id="dialog")
        self.row = {
            "id": AUTOMATION, "owner_id": OWNER, "revision": 1, "paused": True,
            "definition": self.definition.model_dump_json(),
        }
        account = Grant(
            id=GRANT, kind="gitlab", revision=1, credential="", read_only=True,
            policy={"excluded_tools": [], "product": {"access": "organization", "base_url": ENDPOINT}},
        )
        self.connections = SimpleNamespace(
            resolve_grants=AsyncMock(return_value=[account]), instance_id_for_grant=AsyncMock(return_value=INSTANCE),
        )
        self.service = SimpleNamespace(
            database=SimpleNamespace(
                sessions=self.sessions,
                security=SimpleNamespace(unseal=lambda _: RECEIVER_CREDENTIAL),
            ),
            connections=self.connections, _row=AsyncMock(return_value=self.row), _writer=AsyncMock(),
            _table=lambda table: table, _context_fingerprint=lambda *args: "fingerprint",
            identity=SimpleNamespace(
                authorize_admission=AsyncMock(),
                legacy_security=SimpleNamespace(decrypt=lambda _: RECEIVER_CREDENTIAL),
            ),
        )
        self.events = ProductAutomationEvents(self.service)
        self.events._event_sources = AsyncMock(return_value={GRANT})
        self.events._webhooks = AsyncMock(return_value={"gitlab": "sealed-synthetic-receiver"})
        async with self.sessions.begin() as db:
            binding = Binding(
                id=AUTOMATION, owner_id=OWNER, authority_version=AUTHORITY, source_revision=1,
                generation=3, state="active", sync_state="ready", definition_digest=definition_digest(self.definition),
            )
            db.add(binding)
            captured = await self.events.capture_authority(db, binding, self.definition)
            db.add(ExecutionContext(
                automation_id=AUTOMATION, generation=3, owner_id=OWNER, authority_version=AUTHORITY,
                connection_ids="[]", workspace_context=json.dumps({"format": CONTEXT_FORMAT, "events": captured}),
                fingerprint="fingerprint",
            ))
        self.assertEqual(captured["webhook_connections"]["gitlab"], {
            "grant_id": GRANT, "instance_id": INSTANCE, "endpoint": ENDPOINT,
        })

    async def send(self, payload, credential=RECEIVER_CREDENTIAL):
        response = Response()
        result = await self.events.receive(AUTOMATION, "gitlab", delivery(payload, credential), response)
        self.assertEqual(response.status_code, 202)
        return result["status"]

    async def inbox(self):
        async with self.sessions() as db:
            return (await db.execute(text("SELECT occurrence,status,context FROM automation_events"))).mappings().all()

    async def test_authenticated_note_has_one_occurrence_and_uses_server_resolved_connection(self):
        payload = example(EVENT, endpoint=ENDPOINT)
        payload["verified_instance_id"] = "attacker-controlled"
        with self.assertRaises(HTTPException) as failure:
            await self.send(payload, "invalid-fixture")
        self.assertEqual(failure.exception.status_code, 401)
        self.assertEqual(await self.send(payload), "accepted")
        payload["extra_delivery_data"] = "different serialized body, same note"
        self.assertEqual(await self.send(payload), "duplicate")
        rows = await self.inbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], PENDING)
        context = json.loads(rows[0]["context"])
        self.assertEqual(context["verified_instance_id"], GRANT)
        self.assertEqual(context["native_generation"], 3)
        self.assertEqual(AgentGraphs.entry_node(
            self.manifest, source="event", connections=(context["verified_instance_id"],), event=EVENT,
        ), "review")

    async def test_foreign_installation_project_and_revocation_do_not_admit(self):
        self.assertEqual(await self.send(example(EVENT, endpoint="https://other.example.test")), "ignored")
        payload = example(EVENT, endpoint=ENDPOINT)
        payload["project"]["id"] = 18
        self.assertEqual(await self.send(payload), "ignored")
        self.connections.instance_id_for_grant.return_value = "moved-instance"
        self.assertEqual(await self.send(example(EVENT, endpoint=ENDPOINT)), "ignored")
        self.connections.resolve_grants.side_effect = HTTPException(403, "Revoked")
        payload = example(EVENT, endpoint=ENDPOINT)
        payload["object_attributes"]["id"] += 1
        self.assertEqual(await self.send(payload), "ignored")
        self.assertEqual([row["status"] for row in await self.inbox()], ["ignored"] * 4)

    async def test_revocation_after_receipt_skips_pending_occurrence(self):
        self.assertEqual(await self.send(example(EVENT, endpoint=ENDPOINT)), "accepted")
        occurrence = (await self.inbox())[0]["occurrence"]
        self.connections.resolve_grants.side_effect = HTTPException(403, "Revoked")
        self.service._receipt = AsyncMock(return_value={"status": "skipped"})
        self.service.database.admit_automation = AsyncMock(side_effect=AssertionError("Must not start a turn."))
        self.assertEqual(await self.events.admit(occurrence), {"status": "skipped"})
        self.service.database.admit_automation.assert_not_awaited()
        self.assertEqual((await self.inbox())[0]["status"], "skipped")
