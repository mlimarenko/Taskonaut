"""Signals wake checks; only authoritative wait decisions settle a visit."""

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from pydantic_ai import Conversation
from temporalio.exceptions import ActivityError

from taskonaut.agent_graph_contracts import NodeResult, WaitDecision
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.workflow import TurnWorkflow


class WaitWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def decision(self, kind, *, state="waiting", result=None):
        return WaitDecision(
            kind=kind, wait_id="graph-wait:root:1", wake_at="2026-11-04T00:00:05+00:00" if kind == "sleep" else None,
            result=result,
            progress={
                "wait_id": "graph-wait:root:1", "mode": "timer", "node_id": "pause", "visit": 1,
                "started_at": "2026-11-04T00:00:00+00:00", "deadline": "2026-11-04T00:00:10+00:00",
                "attempts": 0, "state": state, "reason": "Waiting for authored interval",
            },
        )

    async def test_matching_signal_only_rechecks_and_stale_signal_is_ignored(self):
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        prepared = PreparedTurn(scope=RunScope("session", "turn", "actor", "unused"), prompt="")
        result = NodeResult(outcome="satisfied", summary="Elapsed")
        advance = AsyncMock(side_effect=[self.decision("sleep"), self.decision("sleep"),
                                        self.decision("complete", state="satisfied", result=result)])
        waits = 0

        async def wake(predicate, *, timeout):
            nonlocal waits
            waits += 1
            self.assertEqual(timeout, 5)
            before = instance.graph_wait_notice
            instance.wake_graph_wait("graph-wait:old:1")
            self.assertEqual(instance.graph_wait_notice, before)
            self.assertFalse(predicate())
            instance.wake_graph_wait("graph-wait:root:1")
            instance.wake_graph_wait("graph-wait:root:1")
            self.assertTrue(predicate())

        with (
            patch("taskonaut.workflow.workflow.execute_activity", advance),
            patch("taskonaut.workflow.workflow.wait_condition", side_effect=wake),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 4, tzinfo=UTC)),
        ):
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))
        self.assertEqual(output, result)
        self.assertEqual((advance.await_count, waits), (3, 2))
        self.assertIsNone(instance.graph_wait_id)

    async def test_wake_cannot_bypass_revoked_authority(self):
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        prepared = PreparedTurn(scope=RunScope("session", "turn", "actor", "unused"), prompt="")
        with (
            patch("taskonaut.workflow.workflow.execute_activity", new=AsyncMock(side_effect=PermissionError("Revoked"))),
            self.assertRaises(PermissionError),
        ):
            await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))
        self.assertIsNone(instance.graph_wait_id)

    async def test_lost_activity_ack_uses_receipt_only_recovery(self):
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        prepared = PreparedTurn(scope=RunScope("session", "turn", "actor", "unused"), prompt="")
        result = NodeResult(outcome="unavailable", summary="The original check could not be observed.")
        failure = ActivityError(
            "Lost worker acknowledgement", scheduled_event_id=1, started_event_id=2,
            identity="worker-a", activity_type="taskonaut_advance_graph_wait_v1", activity_id="check", retry_state=None,
        )
        execute = AsyncMock(side_effect=[failure, self.decision("complete", state="unavailable", result=result)])
        with patch("taskonaut.workflow.workflow.execute_activity", execute):
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))
        self.assertEqual(output, result)
        self.assertEqual([call.args[0] for call in execute.await_args_list], [
            "taskonaut_advance_graph_wait_v1", "taskonaut_recover_graph_wait_v1",
        ])
