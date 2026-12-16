"""Signals wake checks; only authoritative wait decisions settle a visit."""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from pydantic_ai import Conversation
from temporalio.exceptions import ActivityError

from taskonaut.agent_graph_contracts import (
    NodeLimits,
    NodeResult,
    PredicateWait,
    WaitDecision,
    WaitNode,
)
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.workflow import CONTROL, DETERMINISTIC, TurnWorkflow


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

    async def test_predicate_activity_uses_one_absolute_wait_deadline(self):
        control = dict(CONTROL)
        budget = CONTROL["start_to_close_timeout"] * 3
        start = datetime(2026, 11, 4, tzinfo=UTC)
        initial_deadline = start + budget
        node = WaitNode(
            id="pause", label="Wait", reason="Wait for the external state",
            wait=PredicateWait(operation="read", grant_id="grant", predicate="True",
                               interval_seconds=5, max_attempts=2),
            timeout_seconds=int(budget.total_seconds()),
            limits=NodeLimits(deadline_seconds=int((budget * 2).total_seconds())),
            outcomes=("satisfied", "timeout", "unavailable"),
        )
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        scope = RunScope("session", "turn", "actor", "unused")
        prepared = PreparedTurn(scope=scope, prompt="", graph_node=node)
        result = NodeResult(outcome="timeout", summary="Wait expired")
        now = start
        calls = []

        async def advance(name, *, args, result_type, **options):
            nonlocal now
            self.assertEqual(name, "taskonaut_advance_graph_wait_deadline_v1")
            self.assertIs(result_type, WaitDecision)
            calls.append((args, options))
            index = len(calls)
            decision = self.decision(
                "complete" if index == 4 else "sleep",
                state="timeout" if index == 4 else "waiting",
                result=result if index == 4 else None,
            )
            progress_deadlines = (
                start + budget - timedelta(seconds=30),
                start + budget * 2,
                initial_deadline,
                initial_deadline,
            )
            decision = decision.model_copy(update={
                "progress": decision.progress.model_copy(update={
                    "mode": "read_predicate",
                    "deadline": progress_deadlines[index - 1].isoformat(),
                }),
            })
            now = start + timedelta(seconds=(30, 120, 150, 150)[index - 1])
            instance.graph_wait_notice += 1
            return decision

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=advance),
            patch("taskonaut.workflow.workflow.now", side_effect=lambda: now),
            patch("taskonaut.workflow.workflow.patched", return_value=True),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock) as sleep,
        ):
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))

        self.assertEqual(output, result)
        deadlines = (
            start + budget,
            start + budget - timedelta(seconds=30),
            start + budget - timedelta(seconds=30),
            start + budget - timedelta(seconds=30),
        )
        for (args, options), deadline in zip(calls, deadlines, strict=True):
            self.assertEqual(args, [scope, "turn", deadline.isoformat()])
            self.assertEqual(options["retry_policy"].maximum_attempts, 1)
        for (args, options), expected in zip(calls[:3], (budget, budget - timedelta(seconds=60),
                                                         timedelta(seconds=30)), strict=True):
            self.assertEqual(options["start_to_close_timeout"], expected)
            self.assertEqual(options["schedule_to_close_timeout"], expected)
        self.assertEqual(calls[3][1], DETERMINISTIC)
        sleep.assert_not_awaited()
        self.assertEqual(CONTROL, control)

    async def test_unpatched_predicate_wait_keeps_its_recorded_activity_path(self):
        node = WaitNode(
            id="pause", label="Wait", reason="Wait for the external state",
            wait=PredicateWait(operation="read", grant_id="grant", predicate="True",
                               interval_seconds=5, max_attempts=2),
            timeout_seconds=120, limits=NodeLimits(deadline_seconds=240),
            outcomes=("satisfied", "timeout", "unavailable"),
        )
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        scope = RunScope("session", "turn", "actor", "unused")
        prepared = PreparedTurn(scope=scope, prompt="", graph_node=node)
        result = NodeResult(outcome="satisfied", summary="Ready")
        calls = []

        async def advance(name, *, args, result_type, **options):
            self.assertEqual(name, "taskonaut_advance_graph_wait_v1")
            calls.append((args, options))
            return self.decision("complete", state="satisfied", result=result)

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=advance),
            patch("taskonaut.workflow.workflow.in_workflow", return_value=True),
            patch("taskonaut.workflow.workflow.patched", return_value=False),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 4, tzinfo=UTC)),
        ):
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))

        self.assertEqual(output, result)
        args, options = calls[0]
        self.assertEqual(args, [scope, "turn"])
        self.assertEqual(options, DETERMINISTIC)

    def test_wait_activity_names_keep_two_argument_hints_and_typed_deadline_protocol(self):
        from temporalio.contrib.pydantic import pydantic_data_converter

        from taskonaut.agent_graph_runtime import GRAPH_ACTIVITIES

        definitions = {}
        for function in GRAPH_ACTIVITIES:
            definition = getattr(function, "__temporal_activity_definition")
            definitions[definition.name] = definition
        expected = {
            "taskonaut_advance_graph_wait_v1": [RunScope, str],
            "taskonaut_recover_graph_wait_v1": [RunScope, str],
            "taskonaut_advance_graph_wait_deadline_v1": [RunScope, str, str],
            "taskonaut_recover_graph_wait_deadline_v1": [RunScope, str, str],
        }
        for name, arg_types in expected.items():
            self.assertEqual(definitions[name].arg_types, arg_types)
        converter = pydantic_data_converter.payload_converter
        scope = RunScope("session", "turn", "actor", "unused")
        deadline = "2026-11-04T00:00:10+00:00"
        for name, values in (
            ("taskonaut_advance_graph_wait_v1", [scope, "turn"]),
            ("taskonaut_recover_graph_wait_v1", [scope, "turn"]),
            ("taskonaut_advance_graph_wait_deadline_v1", [scope, "turn", deadline]),
            ("taskonaut_recover_graph_wait_deadline_v1", [scope, "turn", deadline]),
        ):
            arg_types = definitions[name].arg_types
            # Temporal 1.35 only decodes activity inputs with hints when their
            # count matches the recorded arguments.
            if arg_types is not None and len(arg_types) != len(values):
                arg_types = None
            decoded = converter.from_payloads(
                converter.to_payloads(values), type_hints=arg_types,
            )
            self.assertIsInstance(decoded[0], RunScope)
            self.assertEqual(decoded[1], "turn")
            if len(values) == 3:
                self.assertEqual(decoded[2], deadline)
