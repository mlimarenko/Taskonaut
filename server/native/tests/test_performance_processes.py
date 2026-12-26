"""Performance process projections keep durations, coverage and attempts exact."""

import asyncio
import unittest
from types import SimpleNamespace

from taskonaut.analytics_service import (
    _duration_ms,
    _known_int,
    _performance_step,
    _process_cost_view,
    _process_steps,
)


def cost(state, known=None, priced=0, unpriced=0, pending=0, not_dispatched=0):
    return SimpleNamespace(
        state=state, known_usd=known, priced_attempts=priced, unpriced_attempts=unpriced,
        pending_attempts=pending, not_dispatched_attempts=not_dispatched,
    )


def attempt(started, finished, *, model="model-a", input_tokens=10, output_tokens=5):
    return SimpleNamespace(
        id=f"attempt-{started}", phase="inference", status="completed", model=model,
        response_model=None, effort=None, started_at=started, finished_at=finished,
        input_tokens=input_tokens, output_tokens=output_tokens, reasoning_tokens=2,
        cost_usd="0.10", cost_status="actual", cost_source="gateway", reserved_usd=None,
    )


class PerformanceProcessTests(unittest.TestCase):
    def test_step_duration_and_model_share_are_exact(self):
        step = SimpleNamespace(
            ordinal=1, node_id="deliver", node_kind="agent", operation=None,
            selection=SimpleNamespace(model="openai-api-gpt-6.1-sol", effort="high"),
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:10+00:00", output_digest="a" * 64,
            attempts=(attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00"),),
            inference_requests=1, attempts_limited=False,
            input_tokens=10, output_tokens=5, reasoning_tokens=2,
            cost=cost("complete", "0.10", priced=1),
        )
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00")
        self.assertEqual(view["duration_ms"], 10_000)
        self.assertEqual(view["model_ms"], 3_000)
        self.assertEqual(view["other_ms"], 7_000)
        self.assertEqual(view["attempts"][0]["duration_ms"], 3_000)
        self.assertEqual(view["model"], "openai-api-gpt-6.1-sol")
        self.assertEqual(view["effort"], "high")

    def test_open_attempt_keeps_unknown_duration_and_full_step_time(self):
        step = SimpleNamespace(
            ordinal=2, node_id="deliver", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at=None, output_digest=None,
            attempts=(attempt("2026-01-01T00:00:01+00:00", None),),
            inference_requests=1, attempts_limited=False,
            input_tokens=None, output_tokens=None, reasoning_tokens=None,
            cost=cost("unknown"),
        )
        view = _performance_step(step, None, "2026-01-01T00:00:20+00:00")
        self.assertEqual(view["duration_ms"], 20_000)
        self.assertEqual(view["model_ms"], 0)
        self.assertEqual(view["other_ms"], 20_000)
        self.assertIsNone(view["attempts"][0]["duration_ms"])

    def test_overlapping_attempts_count_once_without_covering_the_gap(self):
        step = SimpleNamespace(
            ordinal=1, node_id="deliver", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:10+00:00", output_digest="a" * 64,
            attempts=(
                attempt("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:07+00:00"),
                attempt("2026-01-01T00:00:08+00:00", "2026-01-01T00:00:09+00:00"),
                attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:05+00:00"),
            ),
            inference_requests=3, attempts_limited=False,
            input_tokens=30, output_tokens=15, reasoning_tokens=6,
            cost=cost("complete", "0.30", priced=3),
        )
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00")
        self.assertEqual(view["duration_ms"], 10_000)
        self.assertEqual(view["model_ms"], 7_000)
        self.assertEqual(view["other_ms"], 3_000)
        self.assertEqual([row["duration_ms"] for row in view["attempts"]], [4_000, 1_000, 4_000])

    def test_cost_coverage_never_turns_unknown_into_zero(self):
        unknown = SimpleNamespace(cost=cost("unknown"))
        partial = SimpleNamespace(cost=cost("partial", "0.20", priced=1, unpriced=1))
        self.assertEqual(_process_cost_view([])["state"], "unknown")
        self.assertIsNone(_process_cost_view([])["known_usd"])
        aggregate = _process_cost_view([partial])
        self.assertEqual(aggregate["state"], "partial")
        self.assertEqual(aggregate["known_usd"], "0.20")
        self.assertEqual(aggregate["unpriced_attempts"], 1)
        self.assertEqual(_process_cost_view([unknown, partial])["state"], "unknown")

    def test_duration_and_optional_sums_reject_invalid_or_empty_data(self):
        self.assertIsNone(_duration_ms("not-a-time", "2026-01-01T00:00:00+00:00"))
        self.assertIsNone(_duration_ms("2026-01-01T00:00:10+00:00", "2026-01-01T00:00:00+00:00"))
        self.assertEqual(_duration_ms("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"), 1_000)
        self.assertIsNone(_known_int([None, None]))
        self.assertEqual(_known_int([1, None, 2]), 3)


    def test_parallel_step_uses_its_own_finish_not_the_next_start(self):
        first = SimpleNamespace(
            ordinal=1, node_id="parallel", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:20+00:00", output_digest="a" * 64,
            attempts=(attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:19+00:00"),),
            inference_requests=1, attempts_limited=False,
            input_tokens=10, output_tokens=5, reasoning_tokens=2,
            cost=cost("complete", "0.10", priced=1),
        )
        second = SimpleNamespace(
            ordinal=2, node_id="parallel", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:05+00:00",
            finished_at="2026-01-01T00:00:10+00:00", output_digest="b" * 64,
            attempts=(), inference_requests=0, attempts_limited=False,
            input_tokens=None, output_tokens=None, reasoning_tokens=None,
            cost=cost("unknown"),
        )
        views = [
            _performance_step(first, None, "2026-01-01T00:01:00+00:00"),
            _performance_step(second, None, "2026-01-01T00:01:00+00:00"),
        ]
        self.assertEqual([view["duration_ms"] for view in views], [20_000, 5_000])
        self.assertEqual(max(views, key=lambda view: view["duration_ms"])["ordinal"], 1)
        self.assertEqual(views[0]["model_ms"], 18_000)
        self.assertEqual(views[1]["model_ms"], 0)

    def test_attempt_overlap_is_clipped_to_step_interval(self):
        step = SimpleNamespace(
            ordinal=1, node_id="deliver", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:10+00:00", output_digest="a" * 64,
            attempts=(
                attempt("2026-01-01T00:00:08+00:00", "2026-01-01T00:00:15+00:00"),
                attempt("2026-01-01T00:00:09+00:00", "2026-01-01T00:00:12+00:00"),
                attempt("2026-01-01T00:00:11+00:00", "2026-01-01T00:00:13+00:00"),
            ),
            inference_requests=3, attempts_limited=False,
            input_tokens=30, output_tokens=15, reasoning_tokens=6,
            cost=cost("complete", "0.30", priced=3),
        )
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00")
        self.assertEqual(view["duration_ms"], 10_000)
        self.assertEqual(view["model_ms"], 2_000)
        self.assertEqual(view["other_ms"], 8_000)
        self.assertEqual(
            [row["duration_ms"] for row in view["attempts"]],
            [7_000, 3_000, 2_000],
        )

    def test_unreliable_completion_does_not_claim_a_step_duration(self):
        missing_receipt = SimpleNamespace(
            ordinal=1, node_id="parallel", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at=None, output_digest="a" * 64,
            attempts=(attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00"),),
            inference_requests=1, attempts_limited=False,
            input_tokens=10, output_tokens=5, reasoning_tokens=2,
            cost=cost("complete", "0.10", priced=1),
        )
        view = _performance_step(missing_receipt, None, "2026-01-01T00:01:00+00:00")
        self.assertIsNone(view["duration_ms"])
        self.assertEqual(view["model_ms"], 3_000)
        self.assertEqual(view["attempts"][0]["duration_ms"], 3_000)
        ended_run = SimpleNamespace(
            ordinal=1, node_id="parallel", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            finished_at=None, output_digest=None,
            attempts=(), inference_requests=0, attempts_limited=False,
            input_tokens=None, output_tokens=None, reasoning_tokens=None,
            cost=cost("unknown"),
        )
        ended = _performance_step(ended_run, "2026-01-01T00:00:30+00:00", "2026-01-01T00:01:00+00:00")
        self.assertIsNone(ended["duration_ms"])

    def test_long_run_collects_every_step_page_once(self):
        all_steps = [
            SimpleNamespace(
                ordinal=index, node_id=f"node-{index}",
                started_at="2026-01-01T00:00:00+00:00",
                finished_at="2026-01-01T00:00:01+00:00", output_digest="a" * 64,
                attempts=(), input_tokens=10, output_tokens=5, reasoning_tokens=2,
                cost=cost("complete", "0.01", priced=1),
            )
            for index in range(1, 131)
        ]
        calls = []

        class Graphs:
            async def steps(self, db, turn_id, *, after=0, limit=50, objects=None, viewer_id=None):
                calls.append((turn_id, after, limit))
                page = all_steps[after:after + limit]
                more = after + limit < len(all_steps)
                return SimpleNamespace(
                    steps=tuple(page),
                    next_after=page[-1].ordinal if more and page else None,
                    usage=SimpleNamespace(attempts=len(all_steps)),
                )

        rows = asyncio.run(_process_steps(
            SimpleNamespace(graphs=Graphs()), object(), "turn",
        ))
        self.assertEqual(calls, [("turn", 0, 100), ("turn", 100, 100)])
        self.assertEqual([row.ordinal for row in rows], list(range(1, 131)))
        self.assertEqual(_known_int([row.input_tokens for row in rows]), 1_300)
        self.assertEqual(_process_cost_view(rows)["known_usd"], "1.30")

    def test_long_run_keeps_every_visit_past_the_legacy_cap(self):
        all_steps = [
            SimpleNamespace(
                ordinal=index, node_id=f"fanout-{index}",
                started_at="2026-01-01T00:00:00+00:00",
                finished_at="2026-01-01T00:00:01+00:00", output_digest="a" * 64,
                attempts=(), input_tokens=10, output_tokens=5, reasoning_tokens=2,
                cost=cost("complete", "0.01", priced=1),
            )
            for index in range(1, 258)
        ]
        calls = []

        class Graphs:
            async def steps(self, db, turn_id, *, after=0, limit=50, objects=None, viewer_id=None):
                calls.append((turn_id, after, limit))
                page = all_steps[after:after + limit]
                more = after + limit < len(all_steps)
                return SimpleNamespace(
                    steps=tuple(page),
                    next_after=page[-1].ordinal if more and page else None,
                    usage=SimpleNamespace(attempts=len(all_steps)),
                )

        rows = asyncio.run(_process_steps(
            SimpleNamespace(graphs=Graphs()), object(), "turn",
        ))
        self.assertEqual(calls, [("turn", 0, 100), ("turn", 100, 100), ("turn", 200, 100)])
        self.assertEqual([row.ordinal for row in rows], list(range(1, 258)))
        self.assertEqual(_known_int([row.input_tokens for row in rows]), 2_570)
        self.assertEqual(_known_int([row.output_tokens for row in rows]), 1_285)
        self.assertEqual(_known_int([row.reasoning_tokens for row in rows]), 514)
        self.assertEqual(_process_cost_view(rows), {
            "state": "complete", "known_usd": "2.57", "priced_attempts": 257,
            "unpriced_attempts": 0, "pending_attempts": 0, "not_dispatched_attempts": 0,
        })

    def test_process_steps_stops_on_empty_and_stalled_pages(self):
        step = SimpleNamespace(
            ordinal=7, node_id="fanout-7",
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:01+00:00", output_digest="a" * 64,
            attempts=(), input_tokens=10, output_tokens=5, reasoning_tokens=2,
            cost=cost("complete", "0.01", priced=1),
        )

        class Empty:
            async def steps(self, db, turn_id, *, after=0, limit=50, objects=None, viewer_id=None):
                return SimpleNamespace(
                    steps=(), next_after=7, usage=SimpleNamespace(attempts=0),
                )

        class Stalled:
            async def steps(self, db, turn_id, *, after=0, limit=50, objects=None, viewer_id=None):
                return SimpleNamespace(
                    steps=(step,), next_after=0, usage=SimpleNamespace(attempts=1),
                )

        self.assertEqual(asyncio.run(_process_steps(
            SimpleNamespace(graphs=Empty()), object(), "turn",
        )), [])
        stalled = asyncio.run(_process_steps(
            SimpleNamespace(graphs=Stalled()), object(), "turn",
        ))
        self.assertEqual([row.ordinal for row in stalled], [7])


class MeasuredProcessCountTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_measured_runs_survive_missing_detail_and_respect_filters(self):
        from datetime import UTC, datetime, timedelta
        from unittest.mock import AsyncMock

        from fastapi import HTTPException
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from taskonaut.agent_graph_models import AgentGraphAdmission
        from taskonaut.analytics_service import processes
        from taskonaut.inference_usage import InferenceUsage
        from taskonaut.models import Turn, User

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            for table in (User.__table__, Turn.__table__, AgentGraphAdmission.__table__, InferenceUsage.__table__):
                await connection.run_sync(table.create)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        admin = SimpleNamespace(id="admin", role="admin", enabled=True, auth_version=1)
        lookup = AsyncMock(return_value=admin)
        runtime = SimpleNamespace(database=SimpleNamespace(sessions=sessions, user=lookup))
        now = datetime.now(UTC)
        async with sessions.begin() as db:
            for index, (run, actor, age) in enumerate([
                ("a", "actor-a", 1), ("a", "actor-a", 2), ("b", "actor-b", 3),
                ("too-old", "actor-a", 9), (None, "actor-a", 1), ("", "actor-a", 1),
            ]):
                db.add(InferenceUsage(
                    id=str(index), request_key=str(index), session_id="s", turn_id="child", actor_id=actor,
                    model="recorded-model", provider_scope="scope", status="completed",
                    created_at=(now - timedelta(days=age)).isoformat(), graph_run_id=run,
                ))
        report = await processes(runtime, admin, None, None, None, None, None, 12, 0)
        self.assertEqual(report, {"processes": [], "total": 2, "limit": 12, "offset": 0})
        report = await processes(runtime, admin, None, None, "recorded-model", None, "actor-a", 12, 0)
        self.assertEqual(report["total"], 1)
        report = await processes(runtime, admin, None, None, None, "completed", None, 12, 0)
        self.assertEqual(report["total"], 0)  # No durable root-turn status.
        lookup.return_value = SimpleNamespace(id="admin", role="admin", enabled=False, auth_version=1)
        with self.assertRaises(HTTPException) as denied:
            await processes(runtime, admin, None, None, None, None, None, 12, 0)
        self.assertEqual(denied.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
