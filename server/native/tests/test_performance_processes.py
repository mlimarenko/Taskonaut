"""Performance process projections keep durations, coverage and attempts exact."""

import unittest
from types import SimpleNamespace

from taskonaut.analytics_service import (
    _duration_ms,
    _known_int,
    _performance_step,
    _process_cost_view,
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
            attempts=(attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:04+00:00"),),
            inference_requests=1, attempts_limited=False,
            input_tokens=10, output_tokens=5, reasoning_tokens=2,
            cost=cost("complete", "0.10", priced=1),
        )
        view = _performance_step(step, "2026-01-01T00:00:10+00:00", None, "2026-01-01T00:01:00+00:00")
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
            attempts=(attempt("2026-01-01T00:00:01+00:00", None),),
            inference_requests=1, attempts_limited=False,
            input_tokens=None, output_tokens=None, reasoning_tokens=None,
            cost=cost("unknown"),
        )
        view = _performance_step(step, None, None, "2026-01-01T00:00:20+00:00")
        self.assertEqual(view["duration_ms"], 20_000)
        self.assertEqual(view["model_ms"], 0)
        self.assertEqual(view["other_ms"], 20_000)
        self.assertIsNone(view["attempts"][0]["duration_ms"])

    def test_overlapping_attempts_count_once_without_covering_the_gap(self):
        step = SimpleNamespace(
            ordinal=1, node_id="deliver", node_kind="agent", operation=None,
            selection=None, started_at="2026-01-01T00:00:00+00:00",
            attempts=(
                attempt("2026-01-01T00:00:03+00:00", "2026-01-01T00:00:07+00:00"),
                attempt("2026-01-01T00:00:08+00:00", "2026-01-01T00:00:09+00:00"),
                attempt("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:05+00:00"),
            ),
            inference_requests=3, attempts_limited=False,
            input_tokens=30, output_tokens=15, reasoning_tokens=6,
            cost=cost("complete", "0.30", priced=3),
        )
        view = _performance_step(step, "2026-01-01T00:00:10+00:00", None, "2026-01-01T00:01:00+00:00")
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


if __name__ == "__main__":
    unittest.main()
