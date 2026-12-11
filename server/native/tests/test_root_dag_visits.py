"""Ready root visits run as isolated children; only the parent settles the run."""

import asyncio
import unittest
import uuid
from collections.abc import Callable
from contextlib import ExitStack, aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.messages import ModelMessagesTypeAdapter
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus, WorkflowUpdateStage
from temporalio.common import WorkflowIDReusePolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.contrib.workflow_streams import PollInput, PollResult, WorkflowStreamClient
from temporalio.exceptions import (
    ApplicationError,
    ChildWorkflowError,
    WorkflowAlreadyStartedError,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from taskonaut.agent_graph_contracts import (
    AgentNode,
    ConditionNode,
    GraphBinding,
    GraphReference,
    NodeResult,
)
from taskonaut.computer_keepalive import Keepalive
from taskonaut.contracts import CompletedTurn, PreparedTurn, RunScope
from taskonaut.graph_frontier import GraphFrontier, GraphTerminalReceipt
from taskonaut.history_handoff import HistoryLimits
from taskonaut.live_events import PUBLIC_TOPIC, ResponseStart, publish_workflow_event
from taskonaut.model_catalog import ModelSelection
from taskonaut.product_continuation_errors import (
    GRAPH_MODEL_STEPS_EXHAUSTED_TYPE,
    INFERENCE_GRAPH_MODEL_STEPS_MESSAGE,
)
from taskonaut.product_drain import DrainDecision
from taskonaut.workflow import TurnWorkflow

MODEL = "fake"


def scope_for(turn_id: str, ordinal: int) -> RunScope:
    return RunScope(
        session_id=f"session-{turn_id}", turn_id=turn_id, actor_id="actor", model=MODEL,
        graph=GraphBinding(
            run_id=turn_id, graph=GraphReference(id="dag", revision=1),
            revision_digest="a" * 64, manifest_digest="b" * 64,
            node_id=f"node{ordinal}", visit=ordinal, policy_digest="c" * 64,
        ),
    )


def prepared_for(turn_id: str, ordinal: int) -> PreparedTurn:
    return PreparedTurn(
        scope=scope_for(turn_id, ordinal),
        prompt=f"Run visit {ordinal}.",
        graph_node=AgentNode(
            id=f"node{ordinal}", label=f"Node {ordinal}",
            selection=ModelSelection(model=MODEL, effort=None),
            instructions="Complete this isolated visit.",
            outputs=("result",), outcomes=("done",),
        ),
    )


def visit_payload(turn_id: str, ordinal: int) -> dict:
    """The decoded shape a child workflow returns across the Temporal boundary."""
    scope = scope_for(turn_id, ordinal)
    output = NodeResult(outcome="done", summary=f"visit {ordinal}")
    return {
        "status": "visit_complete", "ordinal": ordinal,
        "scope": TypeAdapter(RunScope).dump_python(scope, mode="json"),
        "conversation": ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode(),
        "output": output.model_dump(mode="json"),
        "workspace": None,
    }


def receipt_for(turn_id: str, ordinal: int) -> GraphTerminalReceipt:
    scope = scope_for(turn_id, ordinal)
    return GraphTerminalReceipt(
        ordinal=ordinal,
        label=f"Node {ordinal}",
        binding=scope.graph,
        output=NodeResult(outcome="done", summary=f"visit {ordinal}"),
        conversation=ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode(),
    )


def child_failure() -> ChildWorkflowError:
    return ChildWorkflowError(
        "child failed", namespace="ns", workflow_id="child", run_id="run",
        workflow_type="TurnWorkflow", initiated_event_id=1, started_event_id=2,
        retry_state=None,
    )


class FakeHandle:
    def __init__(self, payload=None, error: BaseException | None = None, on_await=None):
        self.payload = payload
        self.error = error
        self.cancelled = False
        self.on_await = on_await

    def __await__(self):
        async def resolve():
            if self.on_await is not None:
                self.on_await()
            if self.cancelled:
                raise asyncio.CancelledError()
            if self.error is not None:
                raise self.error
            return self.payload

        return resolve().__await__()

    def cancel(self) -> bool:
        # ``ChildWorkflowHandle`` inherits ``asyncio.Task``; cancel is synchronous.
        self.cancelled = True
        return True


class CoordinatorHarness:
    def __init__(self, turn_id: str):
        self.turn_id = turn_id
        self.events: list[tuple] = []
        self.started: list[tuple[str, int]] = []
        self.handles: list[FakeHandle] = []
        self.saved: list[CompletedTurn] = []
        self.failed: list[tuple] = []
        self.waits: list[tuple] = []
        self.frontiers: list[GraphFrontier] = []
        self.receipts: list[GraphTerminalReceipt] = []

    async def execute(self, name, *positional, **kwargs):
        self.events.append(("activity", name))
        if name == "taskonaut_product_drain_checkpoint_v1":
            return DrainDecision(generation=0, paused=False)
        if name == "taskonaut_prepare_turn_v1":
            if kwargs["args"] != [self.turn_id, True, None, None, None, True]:
                raise AssertionError(f"Unexpected root preparation: {kwargs['args']}")
            return prepared_for(self.turn_id, 1)
        if name == "taskonaut_graph_frontier_v1":
            return self.frontiers.pop(0)
        if name == "taskonaut_graph_terminal_v1":
            self.events.append(("terminal", None))
            return tuple(self.receipts)
        if name == "taskonaut_graph_usage_v1":
            return {"requests": 1}
        if name == "taskonaut_save_answer_v1":
            self.saved.append(positional[0])
            return True
        if name == "taskonaut_terminal_delivery_v1":
            return None
        if name == "taskonaut_save_computer_v1":
            return None
        if name == "taskonaut_fail_turn_v1":
            self.failed.append(kwargs["args"])
            return None
        raise AssertionError(f"Unexpected activity: {name}")

    async def start(self, *args, **kwargs):
        ordinal = kwargs["args"][3]
        self.events.append(("start", ordinal))
        self.started.append((kwargs["id"], ordinal))
        raise NotImplementedError

    async def wait(self, tasks, *, return_when):
        raise NotImplementedError

    def patches(self):
        return (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=self.execute),
            patch("taskonaut.workflow.workflow.start_child_workflow", side_effect=self.start),
            patch("taskonaut.workflow.workflow.wait", side_effect=self.wait),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.patched", return_value=True),
            patch("taskonaut.workflow.workflow.info",
                  return_value=SimpleNamespace(task_queue="queue")),
            patch("taskonaut.workflow.workflow.now",
                  return_value=datetime(2026, 12, 2, tzinfo=UTC)),
            patch("taskonaut.workflow.AgentEventStream"),
        )

    async def run(self) -> dict:
        with ExitStack() as stack:
            for item in self.patches():
                stack.enter_context(item)
            instance = TurnWorkflow(self.turn_id)
            return await instance.run_visit(self.turn_id, coordinate=True)


class RootVisitUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_wave_starts_distinct_identities_and_settles_once(self):
        harness = CoordinatorHarness("turn")

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.events.append(("start", ordinal))
            harness.started.append((kwargs["id"], ordinal))
            return FakeHandle(visit_payload("turn", ordinal))

        async def wait(tasks, *, return_when):
            ordinals = tuple(sorted(handle.payload["ordinal"] for handle in tasks))
            harness.events.append(("wait", ordinals))
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(2, 3), status="active"),
            GraphFrontier(ready_visits=(4,), status="active"),
            GraphFrontier(ready_visits=(), status="completed"),
        ]
        harness.receipts = [receipt_for("turn", 4)]
        result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
        self.assertEqual([ordinal for _id, ordinal in harness.started], [1, 2, 3, 4])
        self.assertEqual(
            [identity for identity, _ordinal in harness.started],
            [f"taskonaut-root-visit:turn:{ordinal}" for ordinal in (1, 2, 3, 4)],
        )
        # Both ready visits of one wave are dispatched before either is joined.
        self.assertEqual(
            [event for event in harness.events if event[0] == "start" and event[1] in (2, 3)],
            [("start", 2), ("start", 3)],
        )
        joint_wave = harness.events.index(("wait", (2, 3)))
        self.assertLess(harness.events.index(("start", 2)), joint_wave)
        self.assertLess(harness.events.index(("start", 3)), joint_wave)
        self.assertEqual(len(harness.saved), 1)
        self.assertLess(harness.events.index(("activity", "taskonaut_save_answer_v1")),
                        harness.events.index(("activity", "taskonaut_terminal_delivery_v1")))
        self.assertEqual(harness.saved[0].scope.graph.visit, 4)
        self.assertEqual(harness.saved[0].output, "visit 4")
        self.assertTrue(harness.saved[0].checkpoint_workspace)
        self.assertEqual(harness.failed, [])

    async def test_completed_frontier_barriers_on_outstanding_handle(self):
        """The DB can settle every visit before both handles return their result."""
        harness = CoordinatorHarness("turn")
        late = FakeHandle(
            visit_payload("turn", 2),
            on_await=lambda: harness.events.append(("resolved", 2)),
        )

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.events.append(("start", ordinal))
            harness.started.append((kwargs["id"], ordinal))
            if ordinal == 2:
                return late
            return FakeHandle(visit_payload("turn", ordinal))

        async def wait(tasks, *, return_when):
            harness.waits.append((return_when, tuple(tasks)))
            ordinals = tuple(sorted(
                handle.payload["ordinal"] for handle in tasks if handle.payload is not None
            ))
            harness.events.append(("wait", ordinals))
            if return_when is asyncio.ALL_COMPLETED:
                return list(tasks), set()
            if any(handle is late for handle in tasks):
                return [handle for handle in tasks if handle is not late], set()
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(2, 3), status="active"),
            GraphFrontier(ready_visits=(), status="completed"),
            GraphFrontier(ready_visits=(), status="completed"),
        ]
        question = "Which users should be able to submit this form?"
        harness.receipts = [receipt_for("turn", 2).model_copy(update={"feedback": question})]
        result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
        terminal_at = harness.events.index(("terminal", None))
        self.assertLess(harness.events.index(("resolved", 2)), terminal_at)
        self.assertEqual(
            next(waits for waits in harness.waits if waits[0] is asyncio.ALL_COMPLETED)[1],
            (late,),
        )
        self.assertFalse(late.cancelled)
        self.assertEqual(len(harness.saved), 1)
        self.assertEqual(harness.saved[0].scope.graph.visit, 2)
        self.assertIn(question, harness.saved[0].output)
        self.assertEqual(harness.failed, [])

    async def test_already_started_identity_is_not_executed_twice(self):
        harness = CoordinatorHarness("turn")

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.events.append(("start", ordinal))
            harness.started.append((kwargs["id"], ordinal))
            self.assertIs(kwargs["id_reuse_policy"], WorkflowIDReusePolicy.REJECT_DUPLICATE)
            self.assertEqual(kwargs["args"], ["turn", None, None, ordinal])
            raise WorkflowAlreadyStartedError(kwargs["id"], "TurnWorkflow")

        async def wait(tasks, *, return_when):
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(), status="completed"),
        ]
        harness.receipts = [receipt_for("turn", 1)]

        with patch("taskonaut.workflow.workflow.sleep", new_callable=AsyncMock) as sleep:
            result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
        sleep.assert_awaited_once()
        self.assertEqual([ordinal for _id, ordinal in harness.started], [1])
        self.assertEqual(harness.started[0][0], "taskonaut-root-visit:turn:1")
        self.assertEqual(len(harness.saved), 1)
        self.assertEqual(harness.saved[0].scope.graph.visit, 1)
        self.assertEqual(harness.failed, [])

    async def test_repeated_ready_ordinal_is_not_dispatched_twice(self):
        harness = CoordinatorHarness("turn")
        waits = 0

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.events.append(("start", ordinal))
            harness.started.append((kwargs["id"], ordinal))
            return FakeHandle(visit_payload("turn", ordinal))

        async def wait(tasks, *, return_when):
            nonlocal waits
            waits += 1
            if waits == 1:
                return [], set()  # the visit is still running
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(1,), status="active"),  # still unsettled
            GraphFrontier(ready_visits=(), status="completed"),
        ]
        harness.receipts = [receipt_for("turn", 1)]
        result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
        self.assertEqual([ordinal for _id, ordinal in harness.started], [1])
        self.assertEqual(len(harness.saved), 1)
        self.assertEqual(harness.saved[0].scope.graph.visit, 1)

    async def test_failed_child_without_durable_receipt_does_not_repeat_work(self):
        harness = CoordinatorHarness("turn")

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.events.append(("start", ordinal))
            harness.started.append((kwargs["id"], ordinal))
            return FakeHandle(error=child_failure())

        async def wait(tasks, *, return_when):
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(1,), status="active"),  # never settled
        ]
        result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "failed"})
        self.assertEqual([ordinal for _id, ordinal in harness.started], [1])
        self.assertEqual(len(harness.failed), 1)
        self.assertEqual(harness.saved, [])

    async def test_failed_child_reports_its_finite_graph_allowance(self):
        harness = CoordinatorHarness("turn")

        async def start(*args, **kwargs):
            ordinal = kwargs["args"][3]
            harness.started.append((kwargs["id"], ordinal))
            failure = child_failure()
            failure.__cause__ = ApplicationError(
                "Product inference admission refused; no new model request was dispatched.",
                type=GRAPH_MODEL_STEPS_EXHAUSTED_TYPE, non_retryable=True,
            )
            return FakeHandle(error=failure)

        async def wait(tasks, *, return_when):
            return list(tasks), set()

        harness.start = start
        harness.wait = wait
        harness.frontiers = [
            GraphFrontier(ready_visits=(1,), status="active"),
            GraphFrontier(ready_visits=(1,), status="active"),  # never settled
        ]
        result = await harness.run()

        self.assertEqual(result, {"turn_id": "turn", "status": "failed"})
        self.assertEqual(len(harness.failed), 1)
        self.assertEqual(harness.failed[0][1], INFERENCE_GRAPH_MODEL_STEPS_MESSAGE)

    async def test_two_terminal_leaves_settle_once_in_either_completion_order(self):
        async def run(order: tuple[int, ...]) -> tuple[str, str, "CoordinatorHarness"]:
            harness = CoordinatorHarness("turn")
            pending = list(order)

            async def start(*args, **kwargs):
                ordinal = kwargs["args"][3]
                harness.started.append((kwargs["id"], ordinal))
                handle = FakeHandle(visit_payload("turn", ordinal))
                harness.handles.append(handle)
                return handle

            async def wait(tasks, *, return_when):
                if return_when is asyncio.ALL_COMPLETED:
                    return list(tasks), set()
                by_ordinal = {handle.payload["ordinal"]: handle for handle in tasks}
                if 1 in by_ordinal and len(by_ordinal) == 1:
                    return [by_ordinal[1]], set()
                if not pending:
                    return list(tasks), set()
                return [by_ordinal[pending.pop(0)]], set()

            harness.start = start
            harness.wait = wait
            second_done = order[1]
            harness.frontiers = [
                GraphFrontier(ready_visits=(1,), status="active"),
                GraphFrontier(ready_visits=(2, 3), status="active"),
                GraphFrontier(ready_visits=(second_done,), status="active"),
                GraphFrontier(ready_visits=(), status="completed"),
            ]
            harness.receipts = [receipt_for("turn", 2), receipt_for("turn", 3)]
            result = await harness.run()
            self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
            self.assertEqual(len(harness.saved), 1)
            self.assertEqual(harness.failed, [])
            self.assertEqual([ordinal for _id, ordinal in harness.started], [1, 2, 3])
            self.assertFalse(any(handle.cancelled for handle in harness.handles))
            return harness.saved[0].output, harness.saved[0].conversation, harness

        first = await run((3, 2))
        second = await run((2, 3))
        self.assertEqual(first[0], second[0])
        self.assertEqual(
            first[0],
            "The graph completed these terminal branches:\n"
            "- Node 2 (node2): visit 2\n"
            "- Node 3 (node3): visit 3",
        )
        self.assertIn("terminal branches", first[1])
        for _output, _conversation, harness in (first, second):
            self.assertEqual(len(harness.saved), 1)
            self.assertEqual(harness.failed, [])

    async def test_cancel_is_synchronous_and_waits_for_the_child(self):
        first = FakeHandle(visit_payload("turn", 1))
        second = FakeHandle(visit_payload("turn", 2))
        active = {1: first, 2: second}
        with patch("taskonaut.workflow.workflow.info",
                   return_value=SimpleNamespace(task_queue="queue")):
            await TurnWorkflow.cancel_root_visits(active)
        self.assertTrue(first.cancelled)
        self.assertTrue(second.cancelled)
        self.assertEqual(active, {})

    async def test_serial_status_keeps_the_cursor_path_and_probes_once(self):
        turn_id = "turn"
        prepared = self.serial_prepared(turn_id)
        calls: list[str] = []
        with ExitStack() as stack:
            for item in self.serial_patches(self.serial_activities(prepared, calls)):
                stack.enter_context(item)
            instance = TurnWorkflow(turn_id)
            first = await instance.run_visit(turn_id, coordinate=True)
            second = await instance.run_visit(turn_id, coordinate=True)

        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        self.assertIs(instance.root_dag, False)
        self.assertEqual(calls.count("taskonaut_graph_frontier_v1"), 1)
        self.assertIn("taskonaut_begin_graph_visit_v1", calls)

    async def test_unpatched_execution_never_reads_the_frontier(self):
        turn_id = "turn"
        prepared = self.serial_prepared(turn_id)
        calls: list[str] = []
        with ExitStack() as stack:
            for item in self.serial_patches(self.serial_activities(prepared, calls)):
                stack.enter_context(item)
            stack.enter_context(patch("taskonaut.workflow.workflow.patched", return_value=False))
            instance = TurnWorkflow(turn_id)
            result = await instance.run(turn_id)

        self.assertEqual(result["status"], "completed")
        self.assertNotIn("taskonaut_graph_frontier_v1", calls)
        self.assertIsNone(instance.root_dag)
        self.assertIn("taskonaut_begin_graph_visit_v1", calls)

    def serial_prepared(self, turn_id: str) -> PreparedTurn:
        return PreparedTurn(
            scope=scope_for(turn_id, 1), prompt="Check directly.",
            graph_node=ConditionNode(
                id="node1", label="Check", predicate="True",
                outcomes=("true", "false", "missing", "error"),
            ),
        )

    def serial_activities(self, prepared: PreparedTurn, calls: list[str]):
        async def execute(name, *positional, **kwargs):
            calls.append(name)
            if name == "taskonaut_product_drain_checkpoint_v1":
                return DrainDecision(generation=0, paused=False)
            if name == "taskonaut_prepare_turn_v1":
                return prepared
            if name == "taskonaut_graph_frontier_v1":
                return GraphFrontier(ready_visits=(), status="serial")
            if name == "taskonaut_begin_graph_visit_v1":
                return prepared
            if name == "taskonaut_history_limits_v1":
                return HistoryLimits(max_bytes=10**9, max_events=10**6)
            if name == "taskonaut_keep_computer_alive_v1":
                from taskonaut.computer_keepalive import Keepalive
                return Keepalive(False)
            if name == "taskonaut_execute_condition_node_v1":
                return NodeResult(outcome="true", summary="Checked")
            if name == "taskonaut_complete_graph_visit_v1":
                return True
            if name == "taskonaut_graph_usage_v1":
                return {"requests": 0}
            if name == "taskonaut_save_answer_v1":
                return True
            if name == "taskonaut_save_computer_v1":
                return None
            self.fail(f"Unexpected activity: {name}")

        return execute

    def serial_patches(self, execute):
        return (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.start_child_workflow",
                  side_effect=AssertionError("a serial admission starts no child")),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.info",
                  return_value=SimpleNamespace(task_queue="queue")),
            patch("taskonaut.workflow.workflow.now",
                  return_value=datetime(2026, 12, 2, tzinfo=UTC)),
            patch("taskonaut.workflow.current", return_value=SimpleNamespace()),
            patch("taskonaut.workflow.AgentEventStream"),
        )

    async def test_root_visit_child_returns_payload_without_shared_settlement(self):
        turn_id = "turn"
        prepared = prepared_for(turn_id, 5)
        output = NodeResult(outcome="done", summary="branch answer")
        shared = []
        activities = []

        async def execute(name, *positional, **kwargs):
            activities.append(name)
            if name == "taskonaut_complete_graph_visit_v1":
                return False  # a DAG visit is never the serial terminal edge
            if name in {
                "taskonaut_save_answer_v1", "taskonaut_stopped_turn_v1",
                "taskonaut_fail_turn_v1", "taskonaut_save_computer_v1",
            }:
                shared.append(name)
                return None
            self.fail(f"Unexpected activity: {name}")

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.AgentEventStream"),
        ):
            instance = TurnWorkflow(turn_id, root_visit=5)
            result = await instance.settle_visit(
                prepared, output,
                Conversation(conversation_id=prepared.scope.conversation_id), None, {},
            )
        self.assertEqual(result["status"], "visit_complete")
        self.assertEqual(result["ordinal"], 5)
        self.assertIs(result["output"], output)
        self.assertEqual(activities, ["taskonaut_complete_graph_visit_v1"])
        self.assertEqual(shared, [])

    async def test_root_visit_cannot_defer_the_shared_turn(self):
        prepared = prepared_for("turn", 6)
        with patch("taskonaut.workflow.AgentEventStream"):
            instance = TurnWorkflow("turn", root_visit=6)
        with self.assertRaises(ApplicationError):
            await instance.settle_visit(
                prepared, object(), Conversation(conversation_id="c"), None, {},
            )


class DagState:
    def __init__(self):
        self.prepared: list[int] = []
        self.completed: list[int] = []
        self.answered: list[CompletedTurn] = []
        self.failed: list[tuple] = []
        self.barrier = asyncio.Barrier(2)

    def frontier(self) -> GraphFrontier:
        if 1 not in self.completed:
            return GraphFrontier(ready_visits=(1,), status="active")
        ready = tuple(ordinal for ordinal in (2, 3) if ordinal not in self.completed)
        if ready:
            return GraphFrontier(ready_visits=ready, status="active")
        if 4 not in self.completed:
            return GraphFrontier(ready_visits=(4,), status="active")
        return GraphFrontier(ready_visits=(), status="completed")


class VisitAgent:
    """Native iterator stand-in with a separate run and conversation per visit."""

    def __init__(self, on_visit: Callable[[RunScope], None] | None = None):
        self.runs: list[int] = []
        self.on_visit = on_visit

    @asynccontextmanager
    async def iter(self, prompt, *, deps=None, **kwargs):
        ordinal = deps.graph.visit
        self.runs.append(ordinal)
        if self.on_visit is not None:
            self.on_visit(deps)
        conversation = Conversation(conversation_id=deps.conversation_id)
        result = SimpleNamespace(
            output=NodeResult(outcome="done", summary=f"visit {ordinal}"),
            conversation=conversation, usage=conversation.usage,
            workspace=SimpleNamespace(ref=None),
        )

        class Run:
            def __init__(self):
                self.result = result

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        yield Run()


@activity.defn(name="taskonaut_product_drain_checkpoint_v1")
async def unpaused(turn_id: str, boundary: str, observe_only: bool = False) -> DrainDecision:
    return DrainDecision(generation=0, paused=False)


@activity.defn(name="taskonaut_begin_graph_visit_v1")
async def begin_visit(prepared: PreparedTurn) -> PreparedTurn:
    return prepared


@activity.defn(name="taskonaut_history_limits_v1")
async def no_rollover() -> HistoryLimits:
    return HistoryLimits(max_bytes=10**9, max_events=10**6)


@activity.defn(name="taskonaut_keep_computer_alive_v1")
async def no_computer(scope: RunScope) -> Keepalive:
    return Keepalive(False)


@activity.defn(name="taskonaut_graph_usage_v1")
async def one_request(scope: RunScope, conversation: str) -> dict:
    return {"requests": 1}


@activity.defn(name="taskonaut_save_computer_v1")
async def save_computer(turn_id: str, reference: dict | None) -> None:
    return None


@activity.defn(name="taskonaut_terminal_delivery_v1")
async def terminal_delivery(turn_id: str) -> str | None:
    return None


class RootDagTemporalTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_visits_run_as_distinct_children_and_settle_once(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = DagState()
        agent = VisitAgent()
        runtime = SimpleNamespace(agent=agent, models={MODEL: object()})

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            caller_workflow_id: str | None = None, require_caller_binding: bool = False,
        ) -> PreparedTurn:
            self.assertTrue(require_caller_binding)
            self.assertEqual(caller_workflow_id, TurnWorkflow.turn_workflow_id(turn_id) if root_visit else None)
            if root_visit is None:
                return prepared_for(turn_id, 1)
            state.prepared.append(root_visit)
            if root_visit in (2, 3):
                # Both children must be executing at once to leave this barrier.
                await asyncio.wait_for(state.barrier.wait(), timeout=10)
            return prepared_for(turn_id, root_visit)

        @activity.defn(name="taskonaut_graph_frontier_v1")
        async def frontier(turn_id: str) -> GraphFrontier:
            return state.frontier()

        @activity.defn(name="taskonaut_graph_terminal_v1")
        async def terminal(turn_id: str) -> tuple[GraphTerminalReceipt, ...]:
            return (receipt_for(turn_id, 4),)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            self.assertEqual(output.summary, f"visit {scope.graph.visit}")
            state.completed.append(scope.graph.visit)
            return False

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save(answer: CompletedTurn) -> bool:
            state.answered.append(answer)
            return True

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics: dict | None = None) -> None:
            state.failed.append((turn_id, message))

        @activity.defn(name="taskonaut_preserve_failed_workspace_v1")
        async def preserve_failed_workspace(turn_id: str) -> None:
            return None

        activities = [
            unpaused, prepare, begin_visit, no_rollover, no_computer, frontier, terminal, complete, one_request,
            save, save_computer, fail, terminal_delivery, preserve_failed_workspace,
        ]
        # The workflow sandbox needs the conversation adapters resolved before
        # the fake iterator serializes their result.
        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-dag-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue, workflows=[TurnWorkflow],
                    activities=activities, max_concurrent_activities=10,
                ):
                    result = await env.client.execute_workflow(
                        TurnWorkflow.run, turn_id, id=TurnWorkflow.turn_workflow_id(turn_id),
                        task_queue=queue, execution_timeout=timedelta(seconds=30),
                    )
                for ordinal in (1, 2, 3, 4):
                    handle = env.client.get_workflow_handle(
                        TurnWorkflow.root_visit_workflow_id(turn_id, ordinal),
                    )
                    description = await handle.describe()
                    self.assertEqual(description.status, WorkflowExecutionStatus.COMPLETED)

        self.assertEqual(result, {"turn_id": turn_id, "status": "completed"})
        self.assertEqual(sorted(state.prepared), [1, 2, 3, 4])
        self.assertEqual(sorted(state.completed), [1, 2, 3, 4])
        self.assertEqual(sorted(agent.runs), [1, 2, 3, 4])
        self.assertEqual(state.failed, [])
        self.assertEqual(len(state.answered), 1)
        self.assertEqual(state.answered[0].scope.graph.visit, 4)
        self.assertEqual(state.answered[0].output, "visit 4")
        self.assertTrue(state.answered[0].checkpoint_workspace)
        ConversationTypeAdapter.validate_json(state.answered[0].conversation)

    async def test_pause_between_parallel_wave_and_join(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = DagState()
        agent = VisitAgent()
        both_started = asyncio.Event()
        releases = {2: asyncio.Event(), 3: asyncio.Event()}
        parked = asyncio.Event()
        paused = False
        observations = []
        runtime = SimpleNamespace(agent=agent, models={MODEL: object()})

        @activity.defn(name="taskonaut_product_drain_checkpoint_v1")
        async def drain(turn_id: str, boundary: str, observe_only: bool = False) -> DrainDecision:
            owner = activity.info().workflow_id
            observations.append((owner, boundary, observe_only, paused, tuple(state.completed)))
            if paused and not observe_only and owner == TurnWorkflow.turn_workflow_id(turn_id):
                parked.set()
            return DrainDecision(generation=1 if paused else 2, paused=paused)

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            caller_workflow_id: str | None = None, require_caller_binding: bool = False,
        ) -> PreparedTurn:
            self.assertTrue(require_caller_binding)
            self.assertEqual(caller_workflow_id, TurnWorkflow.turn_workflow_id(turn_id) if root_visit else None)
            if root_visit is None:
                return prepared_for(turn_id, 1)
            state.prepared.append(root_visit)
            if 2 in state.prepared and 3 in state.prepared:
                both_started.set()
            return prepared_for(turn_id, root_visit)

        @activity.defn(name="taskonaut_graph_frontier_v1")
        async def frontier(turn_id: str) -> GraphFrontier:
            return state.frontier()

        @activity.defn(name="taskonaut_graph_terminal_v1")
        async def terminal(turn_id: str) -> tuple[GraphTerminalReceipt, ...]:
            return (receipt_for(turn_id, 4),)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            ordinal = scope.graph.visit
            if ordinal in releases:
                await releases[ordinal].wait()
            state.completed.append(ordinal)
            return False

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save(answer: CompletedTurn) -> bool:
            state.answered.append(answer)
            return True

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics: dict | None = None) -> None:
            state.failed.append((turn_id, message))

        @activity.defn(name="taskonaut_preserve_failed_workspace_v1")
        async def preserve_failed_workspace(turn_id: str) -> None:
            return None

        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        activities = [
            drain, prepare, begin_visit, no_rollover, no_computer, frontier, terminal,
            complete, one_request, save, save_computer, fail, terminal_delivery, preserve_failed_workspace,
        ]
        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-drain-{uuid.uuid4()}"
                async with Worker(env.client, task_queue=queue, workflows=[TurnWorkflow],
                                  activities=activities, max_concurrent_activities=10):
                    parent = await env.client.start_workflow(
                        TurnWorkflow.run, turn_id, id=TurnWorkflow.turn_workflow_id(turn_id),
                        task_queue=queue, execution_timeout=timedelta(seconds=30),
                    )
                    await asyncio.wait_for(both_started.wait(), 10)
                    paused = True
                    await parent.signal(TurnWorkflow.maintenance_changed, 1)
                    releases[2].set()
                    child = env.client.get_workflow_handle(TurnWorkflow.root_visit_workflow_id(turn_id, 2))
                    await asyncio.wait_for(child.result(), 10)
                    self.assertFalse(parked.is_set())
                    self.assertNotIn(3, state.completed)
                    self.assertNotIn(4, state.prepared)
                    releases[3].set()
                    await asyncio.wait_for(parked.wait(), 10)
                    self.assertEqual(sorted(state.completed), [1, 2, 3])
                    self.assertNotIn(4, state.prepared)
                    self.assertEqual(state.answered, [])
                    paused = False
                    await parent.signal(TurnWorkflow.maintenance_changed, 2)
                    result = await asyncio.wait_for(parent.result(), 10)

        self.assertEqual(result, {"turn_id": turn_id, "status": "completed"})
        self.assertEqual(sorted(state.completed), [1, 2, 3, 4])
        self.assertEqual(sorted(state.prepared), [1, 2, 3, 4])
        self.assertEqual(sorted(agent.runs), [1, 2, 3, 4])
        self.assertEqual(len(state.answered), 1)
        self.assertEqual(state.failed, [])
        self.assertTrue(any(paused and observe for _, _, observe, paused, _ in observations))
        for owner, boundary, observe, is_paused, completed in observations:
            if is_paused and not observe and owner == TurnWorkflow.turn_workflow_id(turn_id):
                self.assertEqual(boundary, "root_frontier")
                self.assertTrue({2, 3} <= set(completed))

    async def test_settlement_releases_a_parked_stream_poll(self):
        """Terminal settlement detaches read-only polls instead of waiting forever."""
        from test_connector_sandbox import _test_server_download_dir

        turn_id = str(uuid.uuid4())
        state = DagState()
        terminal_started = asyncio.Event()
        release_terminal = asyncio.Event()

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            caller_workflow_id: str | None = None, require_caller_binding: bool = False,
        ) -> PreparedTurn:
            return prepared_for(turn_id, 1)

        @activity.defn(name="taskonaut_graph_frontier_v1")
        async def frontier(turn_id: str) -> GraphFrontier:
            return GraphFrontier(ready_visits=(), status="completed")

        @activity.defn(name="taskonaut_graph_terminal_v1")
        async def terminal(turn_id: str) -> tuple[GraphTerminalReceipt, ...]:
            # Hold settlement until the UI-style poll below is admitted and parked.
            terminal_started.set()
            await release_terminal.wait()
            return (receipt_for(turn_id, 1),)

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save(answer: CompletedTurn) -> bool:
            state.answered.append(answer)
            return True

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics: dict | None = None) -> None:
            state.failed.append((turn_id, message))

        activities = [
            unpaused, prepare, frontier, terminal, one_request, save, save_computer,
            terminal_delivery, fail,
        ]
        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()

        async with await WorkflowEnvironment.start_time_skipping(
            data_converter=pydantic_data_converter,
            download_dest_dir=_test_server_download_dir(),
        ) as env:
            queue = f"root-dag-stream-{uuid.uuid4()}"
            async with Worker(
                env.client, task_queue=queue, workflows=[TurnWorkflow],
                activities=activities,
            ):
                parent = await env.client.start_workflow(
                    TurnWorkflow.run, turn_id, id=TurnWorkflow.turn_workflow_id(turn_id),
                    task_queue=queue, execution_timeout=timedelta(seconds=30),
                )
                await asyncio.wait_for(terminal_started.wait(), 10)
                poll = await parent.start_update(
                    "__temporal_workflow_stream_poll",
                    PollInput(topics=[PUBLIC_TOPIC], from_offset=0),
                    wait_for_stage=WorkflowUpdateStage.ACCEPTED,
                    result_type=PollResult,
                )
                release_terminal.set()
                result = await asyncio.wait_for(parent.result(), 10)
                # The accepted poll must be released, not interrupted by exit.
                batch = await asyncio.wait_for(poll.result(), 10)

        self.assertEqual(result, {"turn_id": turn_id, "status": "completed"})
        self.assertEqual(batch.items, [])
        self.assertFalse(batch.more_ready)
        self.assertEqual(len(state.answered), 1)
        self.assertEqual(state.answered[0].scope.graph.visit, 1)
        self.assertEqual(state.failed, [])

    async def test_serial_visits_keep_public_events_readable_before_terminal(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        visit_a_finished = asyncio.Event()
        allow_visit_b = asyncio.Event()
        visit_b_gated = asyncio.Event()
        release_terminal = asyncio.Event()
        prepared_visits: list[int] = []
        answered: list[CompletedTurn] = []
        failed: list[tuple] = []

        agent = VisitAgent(lambda scope: publish_workflow_event(
            ResponseStart(run_id=scope.turn_id, step=scope.graph.visit),
        ))

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            caller_workflow_id: str | None = None, require_caller_binding: bool = False,
        ) -> PreparedTurn:
            ordinal = len(prepared_visits) + 1
            prepared_visits.append(ordinal)
            if ordinal == 2:
                await allow_visit_b.wait()
            return prepared_for(turn_id, ordinal)

        @activity.defn(name="taskonaut_graph_frontier_v1")
        async def frontier(turn_id: str) -> GraphFrontier:
            return GraphFrontier(ready_visits=(), status="serial")

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            if scope.graph.visit == 1:
                visit_a_finished.set()
                return False
            visit_b_gated.set()
            await release_terminal.wait()
            return True

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save(answer: CompletedTurn) -> bool:
            answered.append(answer)
            return True

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics: dict | None = None) -> None:
            failed.append((turn_id, message))

        activities = [
            unpaused, prepare, begin_visit, no_rollover, no_computer, frontier, complete, one_request,
            save, save_computer, terminal_delivery, fail,
        ]
        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        runtime = SimpleNamespace(agent=agent, models={MODEL: object()})

        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"serial-stream-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue, workflows=[TurnWorkflow],
                    activities=activities,
                ):
                    parent = await env.client.start_workflow(
                        TurnWorkflow.run, turn_id, id=TurnWorkflow.turn_workflow_id(turn_id),
                        task_queue=queue, execution_timeout=timedelta(seconds=30),
                    )
                    await asyncio.wait_for(visit_a_finished.wait(), 10)
                    stream = WorkflowStreamClient(parent, client=env.client)

                    async def next_frame(offset: int):
                        async with aclosing(stream.subscribe(
                            [PUBLIC_TOPIC], from_offset=offset, result_type=ResponseStart,
                        )) as events:
                            return await asyncio.wait_for(anext(events), 10)

                    # A has left its agent context, and B has not started yet.
                    item_a = await next_frame(0)
                    self.assertEqual((item_a.offset, item_a.data.step), (0, 1))

                    allow_visit_b.set()
                    await asyncio.wait_for(visit_b_gated.wait(), 10)
                    item_b = await next_frame(item_a.offset + 1)
                    self.assertEqual((item_b.offset, item_b.data.step), (1, 2))
                    self.assertEqual((item_a.data.run_id, item_b.data.run_id), (turn_id, turn_id))

                    parked = await asyncio.wait_for(parent.start_update(
                        "__temporal_workflow_stream_poll",
                        PollInput(topics=[PUBLIC_TOPIC], from_offset=item_b.offset + 1),
                        wait_for_stage=WorkflowUpdateStage.ACCEPTED,
                        result_type=PollResult,
                    ), 10)
                    release_terminal.set()
                    result = await asyncio.wait_for(parent.result(), 10)
                    batch = await asyncio.wait_for(parked.result(), 10)

        self.assertEqual(result, {"turn_id": turn_id, "status": "completed"})
        self.assertEqual(batch.items, [])
        self.assertFalse(batch.more_ready)
        self.assertEqual(prepared_visits, [1, 2])
        self.assertEqual(agent.runs, [1, 2])
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0].scope.graph.visit, 2)
        self.assertEqual(failed, [])
