"""Physical attempts are attributed once; an unreported price stays unknown."""

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphStepCost,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Event, Turn
from taskonaut.usage_attribution import amount, cost, latest, record, retried, run, visit


def row(
    *, id: str = "row-1", request_key: str | None = None, operation: str | None = "inference",
    status: str = "completed", cost_usd: str | None = "0.001", cost_status: str | None = "actual",
    created_at: str = "2026-01-01T00:00:00+00:00",
    finished_at: str | None = "2026-01-01T00:00:05+00:00",
    input_tokens: int | None = 10, output_tokens: int | None = 5,
) -> InferenceUsage:
    """One detached ledger row; the projection only reads allowlisted columns."""
    return InferenceUsage(
        id=id, request_key=request_key or id, session_id="session", turn_id="turn",
        actor_id="actor", model="test", provider_scope="scope", operation=operation,
        created_at=created_at, finished_at=finished_at, status=status,
        cost_status=cost_status, cost_usd=cost_usd,
        cost_source="gateway" if cost_usd is not None else None,
        input_tokens=input_tokens, output_tokens=output_tokens,
        graph_run_id="turn", graph_visit=1,
    )


def attempts(*rows: InferenceUsage) -> tuple:
    return tuple(record(item) for item in rows)


class CostCoverageTests(unittest.TestCase):
    def test_an_unreported_amount_is_null_and_never_zero(self):
        assessment = visit(attempts(row(cost_usd=None, cost_status="missing")))

        self.assertEqual(assessment.cost.state, "unknown")
        self.assertIsNone(assessment.cost.known_usd)
        self.assertIsNone(assessment.attempts[0].cost_usd)
        self.assertEqual(assessment.attempts[0].cost_status, "missing")
        self.assertEqual(assessment.cost.unpriced_attempts, 1)

    def test_a_reported_zero_stays_a_priced_zero(self):
        assessment = visit(attempts(row(cost_usd="0")))

        self.assertEqual(assessment.cost.state, "complete")
        self.assertEqual(assessment.cost.known_usd, "0")
        self.assertEqual(amount("0"), Decimal(0))
        self.assertIsNone(amount(None))

    def test_complete_partial_and_unknown_are_distinct_states(self):
        complete = visit(attempts(
            row(id="row-1", cost_usd="0.001"), row(id="row-2", cost_usd="0.002"),
        ))
        partial = visit(attempts(
            row(id="row-1", cost_usd="0.001"),
            row(id="row-2", cost_usd=None, cost_status="missing"),
        ))
        unknown = visit(attempts(
            row(id="row-1", cost_usd=None, cost_status="missing"),
            row(id="row-2", cost_usd=None, cost_status="missing"),
        ))

        self.assertEqual((complete.cost.state, complete.cost.known_usd), ("complete", "0.003"))
        self.assertEqual((partial.cost.state, partial.cost.known_usd), ("partial", "0.001"))
        # A partly known visit still reports only what the provider reported.
        self.assertEqual((unknown.cost.state, unknown.cost.known_usd), ("unknown", None))
        self.assertEqual(complete.cost, GraphStepCost(
            state="complete", known_usd="0.003", priced_attempts=2,
            unpriced_attempts=0, pending_attempts=0, not_dispatched_attempts=0,
        ))

    def test_pending_and_not_dispatched_attempts_are_counted_not_priced(self):
        assessment = visit(attempts(
            row(id="row-1", status="pending", cost_usd=None, cost_status="missing",
                finished_at=None),
            row(id="row-2", status="not_dispatched", cost_usd=None, cost_status="missing",
                finished_at=None),
            row(id="row-3", cost_usd="0.004"),
        ))

        self.assertEqual(assessment.cost.state, "partial")
        self.assertEqual(assessment.cost.known_usd, "0.004")
        self.assertEqual(
            (assessment.cost.pending_attempts, assessment.cost.not_dispatched_attempts,
             assessment.cost.unpriced_attempts),
            (1, 1, 0),
        )
        self.assertEqual([item.cost_status for item in assessment.attempts],
                         ["pending", "missing", "actual"])

    def test_not_dispatched_rows_alone_never_price_a_request(self):
        assessment = visit(attempts(
            row(cost_usd=None, cost_status="missing", status="not_dispatched", finished_at=None),
        ))

        self.assertEqual((assessment.cost.state, assessment.cost.known_usd), ("unknown", None))
        self.assertEqual(assessment.cost.not_dispatched_attempts, 1)

    def test_unreadable_amounts_are_unknown_not_dropped(self):
        assessment = visit(attempts(row(cost_usd="not-a-price", cost_status="actual")))

        self.assertEqual((assessment.cost.state, assessment.cost.known_usd), ("unknown", None))
        self.assertEqual(assessment.cost.unpriced_attempts, 1)


class AttemptOperationTests(unittest.TestCase):
    def test_context_preparation_and_inference_stay_separate(self):
        assessment = visit(attempts(
            row(id="row-1", operation="context_preparation", cost_usd="0.001"),
            row(id="row-2", operation="inference", cost_usd="0.002"),
            row(id="row-3", operation=None, cost_usd="0.003"),
        ))

        self.assertEqual([item.phase for item in assessment.attempts],
                         ["context_preparation", "inference", "unrecorded"])

        totals = run([("invocation", "agent", attempts(
            row(id="row-1", operation="context_preparation", cost_usd="0.001"),
            row(id="row-2", operation="inference", cost_usd="0.002"),
            row(id="row-3", operation=None, cost_usd="0.003"),
        ))])
        self.assertEqual(
            (totals.attempts, totals.inference_attempts, totals.context_preparation_attempts,
             totals.unrecorded_attempts),
            (3, 1, 1, 1),
        )

    def test_a_retry_chain_counts_attempts_after_the_terminal_failure(self):
        chain = attempts(
            row(id="row-1", status="failed", created_at="2026-01-01T00:00:00+00:00"),
            row(id="row-2", status="interrupted", created_at="2026-01-01T00:00:10+00:00"),
            row(id="row-3", status="completed", created_at="2026-01-01T00:00:20+00:00"),
        )

        self.assertEqual(retried(chain), 2)
        self.assertEqual(visit(chain).retried_attempts, 2)
        self.assertEqual(retried(attempts(row(id="row-1"), row(id="row-2"))), 0)

        restarted = attempts(
            row(id="row-1", status="failed", created_at="2026-01-01T00:00:00+00:00"),
            row(id="row-2", status="completed", created_at="2026-01-01T00:00:10+00:00"),
            row(id="row-3", status="failed", created_at="2026-01-01T00:00:20+00:00"),
            row(id="row-4", status="completed", created_at="2026-01-01T00:00:30+00:00"),
        )
        self.assertEqual(retried(restarted), 2)

    def test_one_ledger_row_is_counted_once(self):
        duplicated = (record(row(id="row-1")), record(row(id="row-1")))

        self.assertEqual(visit(duplicated).cost.known_usd, "0.001")
        self.assertEqual(run([("invocation", "agent", duplicated)]).attempts, 1)


class RunAttributionTests(unittest.TestCase):
    def test_repeated_and_delegated_visits_are_counted_without_double_pricing(self):
        child = attempts(row(id="child-1", cost_usd="0.002", request_key="child-1"))
        parent = attempts(row(id="parent-1", cost_usd="0.001", request_key="parent-1"))
        totals = run([
            ("invocation", "agent", parent),
            ("invocation", "agent", parent),
            ("invocation", "child", child),
            (None, "agent", attempts()),
        ])

        self.assertEqual((totals.repeated_visits, totals.delegated_visits), (1, 3))
        self.assertEqual(totals.attempts, 2)
        self.assertEqual((totals.known_usd, totals.cost_state), ("0.003", "complete"))

    def test_a_reservation_is_one_hold_per_request_key(self):
        duplicated_hold = (
            row(id="row-1", request_key="request-1", cost_usd=None, cost_status="missing"),
            row(id="row-2", request_key="request-1", cost_usd=None, cost_status="missing"),
        )
        recorded = tuple(record(item, "0.10") for item in duplicated_hold)

        self.assertEqual(cost(recorded).reservation_usd, "0.1")
        self.assertEqual(cost(recorded).known_usd, None)

    def test_an_incomplete_reservation_set_is_not_reported_as_a_total(self):
        rows = (
            record(row(id="row-1", request_key="request-1", cost_usd=None), "0.10"),
            record(row(id="row-2", request_key="request-2", cost_usd=None), None),
        )

        self.assertIsNone(cost(rows).reservation_usd)
        self.assertEqual(cost(rows).state, "unknown")

    def test_tool_and_computer_charges_are_recorded_evidence_not_prices(self):
        totals = run([], tool_reservations=3, compute_tools=True)

        self.assertEqual(
            [(item.kind, item.count, item.reason) for item in totals.unavailable_charges],
            [("tool", 3, "units_only"), ("computer", None, "not_recorded")],
        )
        self.assertIsNone(totals.known_usd)

    def test_the_last_durable_update_is_reported_verbatim(self):
        assessment = visit(attempts(
            row(id="row-1", created_at="2026-01-01T00:00:00+00:00",
                finished_at="2026-01-01T00:00:05+00:00"),
            row(id="row-2", created_at="2026-01-01T00:00:30+00:00", finished_at=None),
        ))

        self.assertEqual(assessment.updated_at, "2026-01-01T00:00:30+00:00")
        self.assertEqual(
            latest("2026-01-01T00:00:05+00:00", "2026-01-01T00:00:30+00:00", None),
            "2026-01-01T00:00:30+00:00",
        )
        self.assertIsNone(latest(None, "not-a-time"))


def definition() -> AgentGraphDefinition:
    return AgentGraphDefinition(
        id="graph", name="Graph", entry_node_id="agent",
        nodes=(AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model="test", effort=None),
            outcomes=("done",),
        ),),
        edges=(AgentEdge(id="edge", source_node_id="agent", on_outcome="done", target_node_id=None),),
    )


class StepAttributionTests(unittest.IsolatedAsyncioTestCase):
    """The step projection stays one run-wide view across cursor pages."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (Turn.__table__, AgentGraphAdmission.__table__, AgentGraphRun.__table__,
                          AgentGraphVisit.__table__, AgentGraphReservation.__table__,
                          Event.__table__, InferenceUsage.__table__):
                await connection.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(
            authority_identity=("test", "test", "litellm", None, ("admin", "member")),
            protocol="responses", decision_bound=None,
        )
        self.graphs = AgentGraphs(SimpleNamespace(
            settings=SimpleNamespace(route_for=lambda _alias: self.route),
            security=SimpleNamespace(unseal=lambda value: value),
        ))
        manifest = definition()
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test",
                        status="completed", workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="agent", visit=2, transitions=1,
                                 state="completed"))
            for ordinal, started in ((1, "2026-01-01T00:00:00+00:00"),
                                     (2, "2026-01-01T00:01:00+00:00")):
                db.add(AgentGraphVisit(turn_id="turn", ordinal=ordinal, node_id="agent",
                                       started_at=started))
            db.add(AgentGraphReservation(id="model-1", turn_id="turn", visit=1,
                                         kind="model", identity="m1"))
            db.add(InferenceUsage(
                id="usage-1", request_key="usage-1", session_id="session", turn_id="turn",
                actor_id="actor", model="test", provider_scope="scope",
                operation="context_preparation",
                created_at="2026-01-01T00:00:01+00:00", status="completed",
                cost_status="actual", cost_usd="0.001", input_tokens=10, output_tokens=5,
                graph_run_id="turn", graph_visit=1,
            ))
            db.add(InferenceUsage(
                id="usage-2", request_key="usage-2", session_id="session", turn_id="turn",
                actor_id="actor", model="test", provider_scope="scope", operation="inference",
                created_at="2026-01-01T00:01:01+00:00", status="failed",
                cost_status="missing", cost_usd=None,
                graph_run_id="turn", graph_visit=2,
            ))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_run_usage_is_the_same_on_every_page(self):
        async with self.sessions() as db:
            first = await self.graphs.steps(db, "turn", after=0, limit=1)
            second = await self.graphs.steps(db, "turn", after=1, limit=1)

        self.assertEqual(first.usage, second.usage)
        self.assertEqual((first.usage.attempts, first.usage.priced_attempts,
                          first.usage.unpriced_attempts, first.usage.known_usd,
                          first.usage.cost_state), (2, 1, 1, "0.001", "partial"))
        self.assertEqual(first.steps[0].cost.known_usd, "0.001")
        self.assertIsNone(second.steps[0].cost.known_usd)
        self.assertEqual(second.steps[0].cost.state, "unknown")

    async def test_attempts_separate_context_preparation_from_inference(self):
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        first, second = page.steps
        self.assertEqual([item.phase for item in first.attempts], ["context_preparation"])
        self.assertEqual([item.phase for item in second.attempts], ["inference"])
        self.assertEqual((first.cost.state, second.cost.state), ("complete", "unknown"))
        self.assertEqual((first.delegated, second.delegated), (False, False))
        self.assertEqual(first.updated_at, "2026-01-01T00:00:01+00:00")

    async def test_gap_codes_follow_the_observed_evidence(self):
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        self.assertNotIn("attempt_phase_not_recorded", page.gaps)
        self.assertNotIn("tool_charges_not_recorded", page.gaps)
        self.assertIn("prompts_and_reasoning_not_returned", page.gaps)

        async with self.sessions.begin() as db:
            usage = await db.get(InferenceUsage, "usage-2")
            usage.operation = None
            await db.commit()
        async with self.sessions.begin() as db:
            db.add(AgentGraphReservation(id="tool-1", turn_id="turn", visit=1,
                                         kind="tool", identity="t1"))
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        self.assertIn("attempt_phase_not_recorded", page.gaps)
        self.assertIn("tool_charges_not_recorded", page.gaps)
        self.assertEqual(page.usage.unrecorded_attempts, 1)
        self.assertEqual([item.kind for item in page.usage.unavailable_charges], ["tool"])

    async def test_an_unpriced_run_is_never_reported_as_zero(self):
        async with self.sessions.begin() as db:
            usage = await db.get(InferenceUsage, "usage-1")
            usage.cost_usd = None
            usage.cost_status = "missing"
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        self.assertIsNone(page.usage.known_usd)
        self.assertEqual(page.usage.cost_state, "unknown")
        self.assertIsNone(page.steps[0].cost_usd)
        self.assertEqual(page.steps[0].attempts[0].cost_status, "missing")


if __name__ == "__main__":
    unittest.main()
