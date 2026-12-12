"""Host node dispatch uses activities and the ordinary answer lifecycle."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai import ConversationTypeAdapter
from temporalio.exceptions import ActivityError, ApplicationError

from app.ironrag import READ_TEXT_REVISION
from taskonaut.agent_graph_contracts import (
    ConditionNode,
    DeterministicNode,
    GraphBinding,
    GraphReference,
    NodeLimits,
    NodeResult,
    TimerWait,
    WaitDecision,
    WaitNode,
    WorkspaceCommandSpec,
    WorkspaceNode,
)
from taskonaut.contracts import CompletedTurn, PreparedTurn, RunScope
from taskonaut.history_handoff import HistoryLimits
from taskonaut.product_drain import DrainDecision
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
from taskonaut.workflow import TurnWorkflow


class DeterministicWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def dispatch(
        self, *, terminal=True, accepted=True, operation=None, deadline_seconds=900, workspace=False,
        lost_ack=False, recovery_available=True, timer=False,
    ):
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="unused",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="graph", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64,
                node_id="check", visit=1, policy_digest="c" * 64,
            ),
        )
        prepared = PreparedTurn(
            scope=scope, prompt="Check the retained result.", guidance_input_id="guidance",
            graph_node=ConditionNode(
                id="check", label="Check", predicate="True",
                outcomes=("true", "false", "missing", "error"),
            ),
        )
        if operation is not None:
            prepared.graph_node = DeterministicNode(
                id="check", label="Connector", operation=operation, grant_id="grant",
                outcomes=("success",), limits=NodeLimits(deadline_seconds=deadline_seconds),
            )
        if workspace:
            prepared.graph_node = WorkspaceNode(
                id="check", label="Check workspace", remote_inference=False,
                workspace=RunnerIdentity(
                    runner_id="test", scope=RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key),
                    image="test@sha256:" + "d" * 64, source_sha="e" * 40,
                    storage_id="test-storage", helpers_sha256="f" * 64,
                ),
                command=WorkspaceCommandSpec(
                    argv=("/usr/bin/true",), cwd=".", timeout_seconds=120, max_output_bytes=1024,
                ),
                outcomes=("success", "failure", "timeout", "output_limit"),
            )
        programmatic = operation is not None or workspace
        if timer:
            prepared.graph_node = WaitNode(
                id="check", label="Wait", reason="Allow the authored interval",
                wait=TimerWait(duration_seconds=1), timeout_seconds=5,
                outcomes=("satisfied", "timeout", "unavailable"),
            )
        result = NodeResult(outcome="success" if programmatic else "true", summary="Node completed", data={"result": True})
        if timer:
            result = NodeResult(outcome="satisfied", summary="The authored interval elapsed.")
        calls = []

        async def execute(name, *positional, **kwargs):
            calls.append((name, positional, kwargs))
            if name in {"taskonaut_prepare_turn_v1", "taskonaut_begin_graph_visit_v1"}:
                return prepared
            if name in {"taskonaut_execute_condition_node_v1", "taskonaut_execute_deterministic_node_v1"}:
                self.assertEqual(kwargs["args"], [scope, "guidance"])
                if programmatic:
                    self.assertEqual(kwargs["retry_policy"].maximum_attempts, 1)
                    if workspace:
                        self.assertEqual(kwargs["start_to_close_timeout"].total_seconds(), 150)
                    if lost_ack:
                        raise ActivityError(
                            "Worker lost after retaining the confirmed result", scheduled_event_id=1,
                            started_event_id=2, identity="worker", activity_type=name,
                            activity_id="execute", retry_state=None,
                        )
                return result
            if name == "taskonaut_recover_deterministic_node_v1":
                self.assertEqual(kwargs["args"], [scope, "guidance"])
                if not recovery_available:
                    raise PermissionError("The original effect is not confirmed.")
                return result
            if name == "taskonaut_advance_graph_wait_v1":
                self.assertEqual(kwargs["retry_policy"].maximum_attempts, 1)
                return WaitDecision(
                    kind="complete", wait_id="graph-wait:turn:1", result=result,
                    progress={
                        "wait_id": "graph-wait:turn:1", "mode": "timer", "node_id": "check", "visit": 1,
                        "started_at": "2026-11-04T00:00:00+00:00", "deadline": "2026-11-04T00:00:05+00:00",
                        "attempts": 0, "state": "satisfied", "reason": "Elapsed",
                    },
                )
            if name == "taskonaut_product_drain_checkpoint_v1":
                return DrainDecision(generation=0, paused=False)
            if name == "taskonaut_history_limits_v1":
                return HistoryLimits(max_bytes=10**9, max_events=10**6)
            if name == "taskonaut_preserve_failed_workspace_v1":
                return None
            if name == "taskonaut_complete_graph_visit_v1":
                saved = ConversationTypeAdapter.validate_json(kwargs["args"][2])
                self.assertEqual(saved.usage.requests, 0)
                self.assertEqual(saved.messages[-1].metadata["taskonaut_execution_kind"],
                                 "wait" if timer else "workspace" if workspace else "deterministic" if operation else "condition")
                return terminal
            if name == "taskonaut_graph_usage_v1":
                return {"requests": 0}
            if name == "taskonaut_save_answer_v1":
                self.assertIsInstance(positional[0], CompletedTurn)
                self.assertEqual(positional[0].output, result.summary)
                ConversationTypeAdapter.validate_json(positional[0].conversation)
                return accepted
            if name in {"taskonaut_save_computer_v1", "taskonaut_stopped_turn_v1", "taskonaut_fail_turn_v1"}:
                return None
            self.fail(f"Unexpected activity: {name}")

        agent = SimpleNamespace(iter=Mock(side_effect=AssertionError("agent.iter must not run")))
        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 4, tzinfo=UTC)),
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.current", return_value=SimpleNamespace(agent=agent)),
        ):
            instance = TurnWorkflow("turn")
            if lost_ack and not recovery_available:
                with self.assertRaises(ApplicationError):
                    await instance.run_visit("turn")
                value = None
            else:
                value = await instance.run_visit("turn")
        agent.iter.assert_not_called()
        return value, calls, instance

    async def test_terminal_condition_uses_native_conversation_and_answer_lifecycle(self):
        value, calls, instance = await self.dispatch()
        self.assertEqual(value, {"turn_id": "turn", "status": "completed"})
        self.assertTrue(instance.finished)
        self.assertEqual([name for name, _, _ in calls][-3:], [
            "taskonaut_graph_usage_v1", "taskonaut_save_answer_v1", "taskonaut_save_computer_v1",
        ])

    async def test_timer_wait_uses_shared_native_terminal_lifecycle_without_agent(self):
        value, calls, _ = await self.dispatch(timer=True)
        self.assertEqual(value["status"], "completed")
        self.assertIn("taskonaut_advance_graph_wait_v1", [name for name, _, _ in calls])

    async def test_nonterminal_condition_advances_without_saving_final_answer(self):
        value, calls, _ = await self.dispatch(terminal=False)
        self.assertEqual(value["status"], "graph_continue")
        self.assertNotIn("taskonaut_save_answer_v1", [name for name, _, _ in calls])

    async def test_rejected_answer_uses_stopped_lifecycle(self):
        value, calls, _ = await self.dispatch(accepted=False)
        self.assertEqual(value["status"], "stopped")
        self.assertEqual(calls[-1][0], "taskonaut_stopped_turn_v1")

    async def test_deterministic_activity_never_blindly_retries_or_enters_agent(self):
        for operation in ("gitlab_api_read", "gitlab_api_write"):
            with self.subTest(operation=operation):
                value, calls, _ = await self.dispatch(operation=operation)
                self.assertEqual(value["status"], "completed")
                options = next(options for name, _, options in calls if name == "taskonaut_execute_deterministic_node_v1")
                self.assertEqual(options["start_to_close_timeout"].total_seconds(), 60)

    async def test_long_read_uses_adapter_budget_bounded_by_the_authored_deadline(self):
        for authored, expected in ((85, 85), (180, 150)):
            with self.subTest(authored=authored):
                value, calls, _ = await self.dispatch(operation=READ_TEXT_REVISION, deadline_seconds=authored)
                self.assertEqual(value["status"], "completed")
                options = next(options for name, _, options in calls if name == "taskonaut_execute_deterministic_node_v1")
                self.assertEqual(options["start_to_close_timeout"].total_seconds(), expected)
                self.assertEqual(options["schedule_to_close_timeout"].total_seconds(), 180)

    async def test_workspace_activity_uses_native_lifecycle_without_agent_or_short_connector_timeout(self):
        value, _, _ = await self.dispatch(workspace=True)
        self.assertEqual(value["status"], "completed")

    async def test_workspace_lost_ack_recovers_without_another_command_activity(self):
        value, calls, _ = await self.dispatch(workspace=True, lost_ack=True)
        self.assertEqual(value["status"], "completed")
        names = [name for name, _, _ in calls]
        self.assertEqual(names.count("taskonaut_execute_deterministic_node_v1"), 1)
        self.assertEqual(names.count("taskonaut_recover_deterministic_node_v1"), 1)
        self.assertNotIn("taskonaut_fail_turn_v1", names)

    async def test_lost_execution_ack_recovers_receipt_through_normal_settlement(self):
        value, calls, _ = await self.dispatch(operation="gitlab_api_read", lost_ack=True)
        self.assertEqual(value["status"], "completed")
        names = [name for name, _, _ in calls]
        self.assertEqual(names.count("taskonaut_execute_deterministic_node_v1"), 1)
        self.assertEqual(names.count("taskonaut_recover_deterministic_node_v1"), 1)
        self.assertLess(names.index("taskonaut_recover_deterministic_node_v1"),
                        names.index("taskonaut_complete_graph_visit_v1"))
        self.assertNotIn("taskonaut_fail_turn_v1", names)

    async def test_uncertain_receipt_never_reexecutes_or_advances_the_graph(self):
        value, calls, _ = await self.dispatch(operation="gitlab_api_read", lost_ack=True, recovery_available=False)
        self.assertIsNone(value)
        names = [name for name, _, _ in calls]
        self.assertEqual(names.count("taskonaut_execute_deterministic_node_v1"), 1)
        self.assertEqual(names.count("taskonaut_recover_deterministic_node_v1"), 1)
        self.assertIn("taskonaut_fail_turn_v1", names)
        self.assertNotIn("taskonaut_complete_graph_visit_v1", names)
        self.assertNotIn("taskonaut_save_answer_v1", names)


if __name__ == "__main__":
    unittest.main()
