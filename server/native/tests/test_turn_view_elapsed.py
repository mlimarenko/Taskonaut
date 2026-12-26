"""TurnView elapsed_seconds covers queued, running and finished turns."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from taskonaut.api import turn_elapsed_seconds, turn_view
from taskonaut.api_views import TurnView


def turn(status: str, *, accepted_at: str | None = None, finished_at: str | None = None):
    return SimpleNamespace(
        id="turn-1", model="synthetic-model", status=status, usage="{}", session_id="session-1",
        actor_id="user-1", mode="asap", parent_turn=None, enqueue_id=None, connections="[]",
        accepted_at=accepted_at, error="Run stopped" if status == "failed" else None,
        created_at="2026-11-22T09:00:00+00:00", finished_at=finished_at,
    )


class TurnViewElapsedTests(unittest.TestCase):
    def test_queued_turn_has_no_elapsed_seconds(self):
        view = TurnView.model_validate(turn_view(turn("queued")))
        self.assertIsNone(view.elapsed_seconds)

    def test_running_turn_elapsed_uses_accepted_at_and_current_time(self):
        running = turn("running", accepted_at="2026-11-22T09:00:10+00:00")
        self.assertEqual(turn_elapsed_seconds(running, current=datetime(2026, 11, 22, 9, 1, 0, tzinfo=UTC)), 50.0)
        view = TurnView.model_validate(turn_view(running))
        self.assertIsInstance(view.elapsed_seconds, float)
        self.assertGreaterEqual(view.elapsed_seconds, 0.0)

    def test_finished_turn_elapsed_uses_finished_at_and_never_goes_negative(self):
        completed = turn("completed", accepted_at="2026-11-22T09:00:05+00:00",
                         finished_at="2026-11-22T09:01:35+00:00")
        self.assertEqual(turn_elapsed_seconds(completed), 90.0)
        self.assertEqual(TurnView.model_validate(turn_view(completed)).elapsed_seconds, 90.0)
        backwards = turn("failed", accepted_at="2026-11-22T09:02:00+00:00",
                         finished_at="2026-11-22T09:01:00+00:00")
        self.assertEqual(turn_elapsed_seconds(backwards), 0.0)

    def test_finished_turn_without_accepted_at_uses_created_at(self):
        completed = turn("completed", finished_at="2026-11-22T09:00:45+00:00")
        self.assertEqual(turn_elapsed_seconds(completed), 45.0)


if __name__ == "__main__":
    unittest.main()
