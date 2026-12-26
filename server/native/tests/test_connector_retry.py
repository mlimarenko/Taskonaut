import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_youtrack_tracker_chain as tracker
from app.connector_errors import retry_after_seconds
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    ConnectorRetry,
    ConnectorRetryPolicy,
    GraphAuthorityPolicy,
    LiteralBinding,
)
from taskonaut.agent_graph_models import AgentGraphAuthority, AgentGraphReservation
from taskonaut.agent_graph_retry import schedule
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.models import Effect


class RetryScheduleTests(unittest.TestCase):
    def test_retry_after_does_not_shorten_a_provider_minimum(self):
        future = datetime.now(UTC) + timedelta(minutes=90)
        self.assertIn(retry_after_seconds(format_datetime(future, usegmt=True)), range(5399, 5401))
        self.assertEqual(retry_after_seconds("5400"), 5400)
        self.assertGreater(retry_after_seconds("9" * 10000), 86400)
        self.assertIsNone(retry_after_seconds("invalid"))

    def test_geometric_delays_include_immediate_retry_and_reserve_last_probe(self):
        policy = ConnectorRetryPolicy()
        start = datetime.now(UTC)
        current = start
        deadline = start + timedelta(seconds=900)
        for attempt, seconds in enumerate((0, 5, 30, 180, 625), 1):
            decision = schedule(policy, attempt, "server_error", None, current, deadline)
            self.assertEqual(decision.next_attempt, attempt + 1)
            self.assertEqual(decision.wake_at, current + timedelta(seconds=seconds))
            current = decision.wake_at
        self.assertIsNone(schedule(policy, 6, "server_error", None, current, deadline))

    def test_server_minimum_and_deadlines_win(self):
        policy = ConnectorRetryPolicy(retry_on=("rate_limit",))
        now = datetime.now(UTC)
        end = now + timedelta(seconds=90)
        self.assertIsNone(schedule(policy, 1, "network", None, now, end))
        self.assertIsNone(schedule(policy, 1, "rate_limit", 90, now, end))
        self.assertEqual(schedule(policy, 1, "rate_limit", 25, now, end).wake_at, now + timedelta(seconds=25))
        self.assertIsNone(schedule(policy, 1, "rate_limit", None, end, end))

    def test_policy_rejects_unbounded_or_ambiguous_values(self):
        for invalid in ({"max_attempts": True}, {"max_attempts": 21}, {"retry_on": []},
                        {"retry_on": ["network", "network"]}, {"retry_on": ["any"]},
                        {"window_seconds": 86401}, {"max_interval_seconds": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                ConnectorRetryPolicy(**invalid)


class RetryVisitTests(tracker.WorkFixture):
    shared = True

    async def admit_chain(self, fetch, action, *following):
        fetch = fetch.model_copy(update={
            "inputs": {**fetch.inputs, "create_if_missing": LiteralBinding(value=False)},
            "outcomes": ("success", "failure"), "error_outcome": "failure",
            "retry": ConnectorRetryPolicy(max_attempts=2),
        })
        await super().admit_chain(fetch, action, *following)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.graphs = self.database.graphs
        runtime = patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service))
        runtime.start()
        self.addCleanup(runtime.stop)

    async def retain_authority(self, calls):
        operation = "youtrack_issue_find_or_create"
        authority_id = self.graphs.root_authority_identity("turn")
        self.scope = replace(self.scope, authority_id=authority_id)
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphAuthority(
                id=authority_id, root_turn_id="turn", child_key="root",
                scope_digest=await self.graphs._authority_scope_digest(db, self.scope),
                manifest_digest=self.scope.graph.manifest_digest,
                policy=GraphAuthorityPolicy(
                    models=(), tools=(operation,), grants=(self.grant.id,),
                    capability_pins=self.graphs.capability_pins((operation,)),
                    deadline=datetime.now(UTC) + timedelta(minutes=5), visits=8, transitions=8,
                    model_steps=0, inference_requests=0, tool_calls=calls, output_bytes=262144,
                ).model_dump_json(),
            ))

    async def unavailable(self, attempt=1):
        requests = []

        def respond(request):
            requests.append(request.method)
            return httpx.Response(503, text="internal provider detail")

        with patch("app.integrations.youtrack.httpx.AsyncClient",
                   side_effect=lambda **kw: AsyncClient(transport=httpx.MockTransport(respond), **kw)):
            result = await self.graphs.execute_deterministic(self.scope, "turn", attempt=attempt)
        self.assertEqual(requests, ["GET"])
        return result

    async def test_exact_lookup_recovers_in_one_visit_and_retains_attempts(self):
        await self.retain_authority(2)
        first = await self.unavailable()
        self.assertIsInstance(first, ConnectorRetry)
        result = await self.graphs.execute_deterministic(self.scope, "turn", attempt=first.next_attempt)
        self.assertEqual(result.data["issue_id"], tracker.ISSUE)
        self.assertEqual(self.created_posts, 0)
        async with self.database.sessions() as db:
            effect, = await db.scalars(select(Effect))
            self.assertEqual(effect.state, "confirmed")
            page = await self.graphs.steps(db, "turn")
            step, = page.steps
            self.assertEqual(step.tool_reservations, 2)
            hold, = await db.scalars(select(AgentGraphReservation).where(AgentGraphReservation.kind == "output"))
            self.assertGreater(hold.settled_units, 0)
            self.assertEqual([(a.outcome, a.status_code) for a in step.connector_attempts],
                             [("retry", 503), ("success", None)])
            self.assertNotIn("internal provider detail", page.model_dump_json())
        with self.assertRaises(PermissionError):
            await self.graphs.execute_deterministic(self.scope, "turn", attempt=2)

    async def test_retry_cannot_overdraw_the_root_tool_budget(self):
        await self.retain_authority(1)
        await self.unavailable()
        with self.assertRaises(GraphBudgetExceeded):
            await self.graphs.execute_deterministic(self.scope, "turn", attempt=2)
        self.assertEqual(self.calls, [])

    async def test_final_refusal_settles_without_a_write(self):
        await self.unavailable()
        result = await self.unavailable(attempt=2)
        self.assertEqual(result.outcome, "failure")
        self.assertIn("503", result.summary)
        async with self.database.sessions() as db:
            effect, = await db.scalars(select(Effect))
            self.assertEqual(effect.state, "not_dispatched")
        self.assertEqual(self.created_posts, 0)

    async def test_no_retry_without_a_bound_receipt(self):
        with self.assertRaises(PermissionError):
            await self.graphs.execute_deterministic(self.scope, "turn", attempt=2)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(AgentGraphReservation)))
            _, definition, _ = await self.graphs.definition_for(db, "turn")
            document = definition.model_dump(mode="json")
            self.assertNotIn("connector_retry", document)
            self.assertNotIn("connector_retry_overrides", document)
            with self.assertRaises(ValidationError):
                AgentGraphDefinition.model_validate({**document, "connector_retry_overrides": {"other": {}}})
        self.assertEqual(self.calls, [])
