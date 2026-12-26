"""A provider event continues exactly one pinned wait, once, and only for its own run."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.automation_sources import EventTrigger
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    ExternalWait,
    GraphLimits,
    GraphWaitProgress,
    NodeLimits,
    WaitNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.agent_graph_wait import GraphWaits
from taskonaut.contracts import RunScope
from taskonaut.models import Event, Session, Turn, User
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import REJECTED, RESUMED, ProductAutomationEvents
from taskonaut.product_automation_models import (
    ProductAutomationBinding,
    ProductAutomationOccurrence,
    ProductAutomationTurn,
)
from taskonaut.product_automations import definition_digest
from taskonaut.product_config import CORE_IDENTITY
from taskonaut.security import Security

TRIGGER = {
    "provider": "github", "event": "pull_request", "repository": "group/project",
    "repository_id": 5,
}


def external_wait(**overrides) -> ExternalWait:
    values = {
        "trigger": EventTrigger.model_validate(TRIGGER), "resource": "5:12", "version": "deadbeef",
        "include_body": False, "max_cycles": 4,
    }
    return ExternalWait.model_validate(values | overrides)


class ExternalWaitContractTests(unittest.TestCase):
    def test_only_one_correlatable_provider_event_is_admitted(self):
        with self.assertRaises(ValidationError):
            external_wait(trigger={"provider": "session", "event": "message.posted"})
        with self.assertRaises(ValidationError):
            external_wait(trigger={"provider": "github", "event": "*", "repository": "g/p", "repository_id": 5})
        with self.assertRaises(ValidationError):
            external_wait(trigger={"provider": "webhook", "event": "deploy"})
        with self.assertRaises(ValidationError):
            external_wait(trigger={"provider": "github", "event": "pull_request", "repository": "group/project"})
        with self.assertRaises(ValidationError):
            external_wait(trigger={"provider": "gitlab", "event": "merge_request"})

    def test_projection_stays_inside_the_normalized_event_context(self):
        with self.assertRaises(ValidationError):
            self.node(outputs=("item", "sha", "request_id"))
        with self.assertRaises(ValidationError):
            self.node(outputs=("body",))
        self.node(outputs=("item", "sha", "body"), include_body=True).validate_wait()

    def test_wait_and_graph_deadlines_stay_finite_and_bounded(self):
        self.assertEqual(GraphLimits(deadline_seconds=604800).deadline_seconds, 604800)
        with self.assertRaises(ValidationError):
            GraphLimits(deadline_seconds=604801)
        with self.assertRaises(ValidationError):
            WaitNode(
                id="await", label="Await", outcomes=("satisfied", "timeout", "unavailable"),
                wait=ExternalWait.model_validate({"trigger": TRIGGER, "resource": "5:12"}),
                timeout_seconds=700000, reason="Await", limits=NodeLimits(deadline_seconds=604800),
            )
        with self.assertRaises(ValidationError):
            external_wait(max_cycles=0)
        with self.assertRaises(ValidationError):
            external_wait(max_cycles=65)

    def node(self, outputs: tuple[str, ...], *, include_body: bool = False) -> WaitNode:
        return WaitNode(
            id="await", label="Await", outcomes=("satisfied", "timeout", "unavailable"),
            wait=external_wait(include_body=include_body), timeout_seconds=30, reason="Await the review",
            outputs=outputs, limits=NodeLimits(deadline_seconds=60),
        )


class ExternalEventWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (
                User.__table__, Session.__table__, Turn.__table__, Event.__table__,
                ProductAutomationBinding.__table__, ProductAutomationOccurrence.__table__,
                ProductAutomationTurn.__table__, AgentGraphAdmission.__table__, AgentGraphRun.__table__,
                AgentGraphVisit.__table__, AgentGraphReservation.__table__, AgentGraphAuthority.__table__,
            ):
                await connection.run_sync(table.create)
            await connection.execute(text(
                "CREATE TABLE automation_events (occurrence TEXT PRIMARY KEY, automation_id TEXT, revision INTEGER,"
                " context TEXT, status TEXT, detail TEXT, received_at TEXT, expires_at TEXT)"
            ))
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())

        async def authorize(scope, *, input_id=None, db=None):
            return []

        async def authorize_scope_result(scope, *, input_id=None, db=None):
            return [], None, None

        async def check_guidance(db, turn_id, input_id):
            return None

        async def frontier(db, turn_id):
            return "turn"

        database = SimpleNamespace(
            sessions=self.sessions, security=self.security, authorize_scope=authorize,
            _authorize_scope=authorize_scope_result, _check_input_guidance=check_guidance,
            goals=SimpleNamespace(acceptance_input_frontier=frontier),
        )
        self.graphs = AgentGraphs(database)
        database.graphs = self.graphs
        self.database = database
        self.waits = GraphWaits(database)

        self.node = WaitNode(
            id="await", label="Await", outcomes=("satisfied", "timeout", "unavailable"),
            wait=external_wait(include_body=True), timeout_seconds=30, reason="Await the review",
            outputs=("item", "sha", "title", "body"), limits=NodeLimits(deadline_seconds=60),
        )
        definition = AgentGraphDefinition(
            id="graph", name="Graph", entry_node_id="await", nodes=(self.node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="await", on_outcome=outcome, target_node_id=None)
                        for outcome in self.node.outcomes),
        )
        self.definition = definition
        self.automation = Definition.model_validate({
            "name": "Review follow-up", "prompt": "Review the change.", "harness": CORE_IDENTITY,
            "triggers": [{"id": "event", "event": TRIGGER}],
        })
        routes = self.graphs.route_pins(definition)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin", enabled=True, auth_version=1))
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private",
                           surface="web", status="running", active_turn="turn"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal(""), model="test",
                        status="running", workflow_id="workflow"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(seconds=120)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="await", visit=1, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="await"))
            db.add(ProductAutomationBinding(
                id="a" * 32, owner_id="actor", authority_version="c" * 64, source_revision=1,
                generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(self.automation), synced_generation=1,
            ))
            db.add(ProductAutomationTurn(turn_id="turn", origin_turn_id="turn"))
            db.add(ProductAutomationOccurrence(
                occurrence="occurrence", automation_id="a" * 32, generation=1, source_revision=1,
                trigger_id="event", owner_id="actor", session_id="session", turn_id="turn",
                status="admitted",
            ))
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        self.scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test",
                              graph=binding)
        self.row = {"id": "a" * 32, "owner_id": "actor", "revision": 1, "paused": True,
                    "definition": self.automation.model_dump_json()}
        self.events = ProductAutomationEvents(SimpleNamespace(
            database=database, _table=lambda name: name, connect=AsyncMock(side_effect=OSError),
            identity=SimpleNamespace(authorize_admission=AsyncMock(return_value=None)),
        ))
        self.events._eligible = AsyncMock(return_value=True)

    def delivery(self, **overrides) -> dict:
        return {
            "provider": "github", "event": "pull_request", "action": "closed", "item": "5:12",
            "title": "Fix the login", "body": "Please review.", "url": "https://example.test/pr/12",
            "status": "", "conclusion": "", "branch": "fix/login",
            "repository_id": 5, "repository": "group/project", "sha": "deadbeef",
        } | overrides

    async def pin(self) -> None:
        decision = await self.waits.advance(self.scope, "turn")
        self.assertEqual(decision.kind, "sleep")

    async def deliver(self, delivery: str, context: dict | None = None) -> str:
        async with self.sessions.begin() as db:
            return await self.events.accept_in(db, self.row, delivery, context or self.delivery())

    async def stored(self) -> tuple[dict, dict, GraphWaitProgress]:
        async with self.sessions() as db:
            route_row = await db.scalar(select(Event).where(Event.kind == "graph_wait_route"))
            wait_row = await db.scalar(select(Event).where(Event.kind == "graph_wait"))
            route = json.loads(self.security.unseal(route_row.content))
            state = json.loads(self.security.unseal(wait_row.content))
            return route, state, GraphWaitProgress.model_validate(state["progress"])

    async def receipts(self) -> list[str]:
        async with self.sessions() as db:
            return list((await db.execute(text(
                "SELECT status FROM automation_events ORDER BY received_at, occurrence"
            ))).scalars())

    async def test_route_hit_resumes_the_pinned_run_instead_of_starting_another(self):
        await self.pin()
        self.assertEqual(await self.deliver("delivery-1"), RESUMED)
        route, state, progress = await self.stored()
        self.assertEqual(state["resolution"]["item"], "5:12")
        self.assertEqual(progress.events[-1].status, "accepted")
        self.assertIsNotNone(route["consumed_at"])
        self.assertEqual(await self.receipts(), [RESUMED])
        async with self.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(ProductAutomationOccurrence)))), 1)

    async def test_identical_delivery_resolves_once(self):
        await self.pin()
        self.assertEqual(await self.deliver("delivery-1"), RESUMED)
        self.assertEqual(await self.deliver("delivery-1"), "duplicate")
        self.assertEqual(await self.deliver("delivery-2"), REJECTED)
        _, state, progress = await self.stored()
        self.assertEqual(state["resolution"]["delivery"],
                         "event:" + "a" * 32 + ":" + __import__("hashlib").sha256(b"delivery-1").hexdigest())
        self.assertEqual([entry.status for entry in progress.events], ["accepted", "rejected"])
        self.assertEqual(await self.receipts(), [RESUMED, REJECTED])

    async def test_another_resource_leaves_the_pin_untouched(self):
        await self.pin()
        self.assertEqual(await self.deliver("delivery-1", self.delivery(item="5:99")), "accepted")
        route, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertIsNone(route["consumed_at"])
        self.assertEqual(progress.events, ())
        self.assertEqual(await self.deliver("delivery-2"), RESUMED)

    async def test_wrong_version_rejects_without_effect(self):
        await self.pin()
        self.assertEqual(await self.deliver("delivery-1", self.delivery(sha="other")), REJECTED)
        route, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertIsNone(route["consumed_at"])
        self.assertEqual(progress.events[-1].status, "rejected")
        self.assertEqual(progress.events[-1].reason, "The event is for another version.")
        self.assertEqual(await self.deliver("delivery-2"), RESUMED)

    async def test_changed_automation_generation_rejects_without_effect(self):
        await self.pin()
        async with self.sessions.begin() as db:
            await db.execute(update(ProductAutomationBinding).values(generation=2))
        self.assertEqual(await self.deliver("delivery-1"), REJECTED)
        _, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertEqual(progress.events[-1].reason, "The automation authority changed after the wait was pinned.")

    async def test_changed_requester_authority_rejects_without_effect(self):
        await self.pin()
        async with self.sessions.begin() as db:
            await db.execute(update(User).values(role="member"))
        self.assertEqual(await self.deliver("delivery-1"), REJECTED)
        _, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertEqual(progress.events[-1].reason, "The wait requester's authority changed.")

    async def test_revoked_automation_rejects_without_effect(self):
        await self.pin()
        self.events._eligible = AsyncMock(return_value=False)
        self.assertEqual(await self.deliver("delivery-1"), REJECTED)
        _, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertEqual(progress.events[-1].reason, "The automation authority changed after the wait was pinned.")

    async def test_expired_wait_rejects_without_effect(self):
        await self.pin()
        async with self.sessions.begin() as db:
            wait_row = await db.scalar(select(Event).where(Event.kind == "graph_wait"))
            state = json.loads(self.security.unseal(wait_row.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            wait_row.content = self.security.seal(state)
        self.assertEqual(await self.deliver("delivery-1"), REJECTED)
        _, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertEqual(progress.events[-1].reason, "The pinned wait deadline expired.")

    async def test_consumed_resolution_is_not_replayable(self):
        await self.pin()
        self.assertEqual(await self.deliver("delivery-1"), RESUMED)
        first = await self.waits.advance(self.scope, "turn")
        self.assertEqual((first.kind, first.result.outcome), ("complete", "satisfied"))
        self.assertEqual(first.result.data, {
            "item": "5:12", "sha": "deadbeef", "title": "Fix the login", "body": "Please review.",
        })
        again = await self.waits.advance(self.scope, "turn")
        self.assertEqual((again.kind, again.result.data), ("complete", first.result.data))
        self.assertEqual(await self.deliver("delivery-2"), REJECTED)
        _, state, progress = await self.stored()
        self.assertNotIn("resolution", state)
        self.assertEqual(progress.state, "satisfied")
        self.assertEqual(progress.events[-1].reason, "The correlation was already consumed.")

    async def test_cycle_budget_refuses_the_next_visit(self):
        await self.pin()
        async with self.sessions.begin() as db:
            await db.execute(delete(Event).where(Event.kind.in_(["graph_wait", "graph_wait_route"])))
            for ordinal in range(2, 6):
                db.add(AgentGraphVisit(
                    turn_id="turn", ordinal=ordinal, node_id="await",
                    started_at=datetime.now(UTC).isoformat(),
                ))
            await db.execute(update(AgentGraphRun).values(visit=5))
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        later = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test",
                         graph=binding)
        with self.assertRaises(PermissionError) as raised:
            await self.waits.advance(later, "turn")
        self.assertIn("cycle budget", str(raised.exception))
