"""Subagent step/visit provenance resolution and legacy/security boundaries (TSK-941)."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai_harness.step_persistence import StepEvent

from taskonaut import work_progress
from taskonaut.work_progress import WorkProgress, parse_visit_run_id

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


class ParseVisitRunIdTests(unittest.TestCase):
    def test_parses_visit_and_segmented_visit_run_ids(self):
        self.assertEqual(parse_visit_run_id("turn-1:visit:2"), ("turn-1", 2))
        self.assertEqual(parse_visit_run_id("turn-1:visit:14:segment:3"), ("turn-1", 14))

    def test_rejects_legacy_non_graph_and_invalid_run_ids(self):
        self.assertIsNone(parse_visit_run_id(None))
        self.assertIsNone(parse_visit_run_id(""))
        self.assertIsNone(parse_visit_run_id("turn-1"))
        self.assertIsNone(parse_visit_run_id("turn-1:segment:2"))
        self.assertIsNone(parse_visit_run_id("turn-1:visit:0"))
        self.assertIsNone(parse_visit_run_id("turn-1:visit:257"))
        self.assertIsNone(parse_visit_run_id("turn-1:visit:abc"))
        self.assertIsNone(parse_visit_run_id(":visit:1"))


class NativeSubagentProvenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_visits_parallel_and_nested_subagents_preserve_exact_provenance(self):
        # Visit 1 spawns two parallel subagents (sub-a, sub-b); sub-a spawns nested sub-c.
        # Visit 3 (second visit of same node) spawns sub-d.
        # Legacy sub-legacy has parent_run_id="turn-1" with no visit recorded.
        records = [
            (SimpleNamespace(run_id="sub-a", parent_run_id="turn-1:visit:1", started_at=T0), None, 0),
            (SimpleNamespace(run_id="sub-b", parent_run_id="turn-1:visit:1", started_at=T0), None, 0),
            (SimpleNamespace(run_id="sub-c", parent_run_id="sub-a", started_at=T0), None, 1),
            (SimpleNamespace(run_id="sub-d", parent_run_id="turn-1:visit:3:segment:2", started_at=T0), None, 0),
            (SimpleNamespace(run_id="sub-legacy", parent_run_id="turn-1", started_at=T0), None, 0),
        ]
        labels = {
            "sub-a": SimpleNamespace(name="Cicero", avatar=0),
            "sub-b": SimpleNamespace(name="Popper", avatar=1),
            "sub-c": SimpleNamespace(name="Curie", avatar=2),
            "sub-d": SimpleNamespace(name="Kepler", avatar=3),
            "sub-legacy": SimpleNamespace(name="Euclid", avatar=0),
        }
        provenance_table = {
            ("turn-1", 1): {
                "source_turn_id": "turn-1",
                "source_step_ordinal": 1,
                "source_node_id": "node_review",
                "source_node_name": "Review code",
            },
            ("turn-1", 3): {
                "source_turn_id": "turn-1",
                "source_step_ordinal": 3,
                "source_node_id": "node_review",
                "source_node_name": "Review code",
            },
        }

        class FakeSessionCtx:
            async def __aenter__(self):
                return SimpleNamespace()

            async def __aexit__(self, *_args):
                return False

        async def list_events(*, run_id):
            return [StepEvent(run_id=run_id, kind="run_completed", step_index=1, timestamp=T0)]

        async def latest_snapshot(*, run_id, include_interrupted):
            return SimpleNamespace(messages=[])

        runtime = SimpleNamespace(
            database=SimpleNamespace(sessions=lambda: FakeSessionCtx()),
            stores=SimpleNamespace(steps=SimpleNamespace(list_events=list_events, latest_snapshot=latest_snapshot)),
            product_connections=None,
        )
        turn = SimpleNamespace(id="turn-1", status="completed", session_id="sess-1", actor_id="user-1")

        async def fake_resolve(_db, refs):
            return {ref: provenance_table[ref] for ref in refs if ref in provenance_table}

        async def fake_lineage(*_args, **_kwargs):
            return records, False

        async def fake_labels(*_args, **_kwargs):
            return labels

        async def fake_messages(*_args, **_kwargs):
            return []

        async def fake_events(_self, _turn_id):
            return []

        async def fake_delegated(_self, _turn, **_kwargs):
            return [], False

        with patch.object(work_progress, "resolve_visit_provenance", fake_resolve), \
                patch.object(work_progress, "run_lineage", fake_lineage), \
                patch.object(work_progress, "agent_labels", fake_labels), \
                patch.object(work_progress, "turn_progress", fake_messages), \
                patch.object(work_progress, "progress_secrets", lambda *_: []), \
                patch.object(WorkProgress, "_events", fake_events), \
                patch.object(WorkProgress, "_delegated", fake_delegated):
            view = await WorkProgress(runtime).read(turn)

        by_id = {agent["id"]: agent for agent in view["subagents"]}

        # Two parallel subagents from visit 1 share visit 1 provenance.
        self.assertEqual(by_id["sub-a"]["source_step_ordinal"], 1)
        self.assertEqual(by_id["sub-a"]["source_node_name"], "Review code")
        self.assertEqual(by_id["sub-b"]["source_step_ordinal"], 1)
        self.assertEqual(by_id["sub-b"]["source_node_id"], "node_review")

        # Nested subagent keeps parent_name separate from spawning step visit.
        self.assertEqual(by_id["sub-c"]["parent_name"], "Cicero")
        self.assertEqual(by_id["sub-c"]["source_step_ordinal"], 1)
        self.assertEqual(by_id["sub-c"]["source_node_name"], "Review code")

        # Second visit of same node gets ordinal 3, never collapsed with ordinal 1.
        self.assertEqual(by_id["sub-d"]["source_step_ordinal"], 3)
        self.assertEqual(by_id["sub-d"]["source_node_name"], "Review code")

        # Legacy subagent with no recorded visit gets None (never guessed).
        self.assertIsNone(by_id["sub-legacy"]["source_turn_id"])
        self.assertIsNone(by_id["sub-legacy"]["source_step_ordinal"])
        self.assertIsNone(by_id["sub-legacy"]["source_node_id"])
        self.assertIsNone(by_id["sub-legacy"]["source_node_name"])
