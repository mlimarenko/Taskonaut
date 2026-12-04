"""A root visit keeps its ordinal across a native history checkpoint rollover."""

import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from pydantic_ai import (
    Conversation,
    ConversationTypeAdapter,
    ModelRequest,
    ModelRequestNode,
    ModelResponse,
    TextPart,
)
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.usage import RunUsage
from rollover_parent import RootTurnParent
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.contrib.workflow_streams import WorkflowStreamState
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from test_root_dag_visits import MODEL, prepared_for

from taskonaut.agent_graph_contracts import NodeResult
from taskonaut.computer_keepalive import Keepalive
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.history_handoff import AgentCheckpoint, CheckpointSave, HistoryHandoff, HistoryLimits
from taskonaut.product_drain import DrainDecision
from taskonaut.security import Security
from taskonaut.storage import encrypted_converter
from taskonaut.workflow import TurnWorkflow

ORDINAL = 7


def error_messages(error):
    messages = []
    cause = error.cause
    while cause is not None:
        messages.append(str(cause))
        cause = getattr(cause, "cause", None)
    return messages


def fake_context(scope):
    """The agent graph context the workflow's checkpoint/resume path reads."""
    tool_manager = SimpleNamespace(ctx=None, succeeded_tools=set(), failed_tools=set())
    deps = SimpleNamespace(
        user_deps=scope, agent=None, model=None, model_id=None, usage_limits=None,
        deadline=None, prompt=None, tracer=None, instrumentation_settings=None,
        tool_manager=tool_manager, root_capability=None, capabilities={},
        loaded_capability_ids=set(), discovered_tool_names=set(), cancellation=None,
        durable_operations=None, run_capabilities_by_id=None,
        pending_immediate_dispatches={}, event_stream_replacements={}, workspace=None,
        validation_context=None,
    )
    state = SimpleNamespace(
        usage=RunUsage(), run_step=1, output_retries_used=0, run_id=scope.root_run_id,
        conversation_id=scope.conversation_id, metadata=None, message_history=[],
        pending_messages=[], event_stream_buffer=None, mcp_tool_defs_cache={},
    )
    return SimpleNamespace(state=state, deps=deps)


class RolloverRun:
    """One agent run: the first execution stops at a checkpoint boundary."""

    def __init__(self, scope, *, checkpoint: bool):
        self.usage = RunUsage(requests=1)
        self.pending_messages = []
        self.conversation_id = scope.conversation_id
        self.ctx = fake_context(scope)
        self._checkpoint = checkpoint
        self.result = None if checkpoint else SimpleNamespace(
            output=NodeResult(outcome="done", summary="visit complete"),
            conversation=Conversation(conversation_id=scope.conversation_id),
            usage=RunUsage(requests=1),
            workspace=SimpleNamespace(ref=None),
        )

    def all_messages(self):
        return [ModelResponse(parts=[TextPart("paid answer")])]

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._checkpoint:
            self._checkpoint = False
            return ModelRequestNode(ModelRequest(parts=[]))
        raise StopAsyncIteration


class RolloverAgent:
    def __init__(self):
        self.runs = 0
        self.paid_answers = 0

    @asynccontextmanager
    async def iter(self, prompt, *, deps=None, **kwargs):
        self.runs += 1
        checkpoint = self.runs == 1
        if checkpoint:
            self.paid_answers += 1
        yield RolloverRun(deps, checkpoint=checkpoint)


class RootVisitRolloverTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_three_argument_handoff_loads_the_checkpoint(self):
        from test_connector_sandbox import _test_server_download_dir

        turn_id = str(uuid.uuid4())
        stream = WorkflowStreamState(base_offset=19)
        loaded = []

        @activity.defn(name="taskonaut_product_drain_checkpoint_v1")
        async def drain(turn_id: str, boundary: str) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_maintenance_boundary_v1")
        async def maintenance(turn_id: str, boundary: str, scope=None) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_load_history_checkpoint_v1")
        async def load(saved_turn: str, reference: str, parent: str | None, check_caller: bool) -> None:
            loaded.append((saved_turn, reference, parent, check_caller))
            raise ApplicationError("Checkpoint reached.", non_retryable=True)

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn: str, message: str, diagnostics=None) -> None:
            pass

        security = Security(Fernet.generate_key())
        converter = encrypted_converter(
            security, SimpleNamespace(settings=SimpleNamespace(compress_temporal_payloads=False)),
        )
        async with await WorkflowEnvironment.start_time_skipping(
            data_converter=converter, download_dest_dir=_test_server_download_dir(),
        ) as env:
            queue = f"serial-rollover-{uuid.uuid4()}"
            async with Worker(
                env.client, task_queue=queue, workflows=[TurnWorkflow],
                activities=[drain, maintenance, load, fail],
            ):
                with self.assertRaises(WorkflowFailureError) as failure:
                    await env.client.execute_workflow(
                        TurnWorkflow.run, args=[turn_id, HistoryHandoff("checkpoint-1", stream), None],
                        id=TurnWorkflow.turn_workflow_id(turn_id), task_queue=queue,
                        execution_timeout=timedelta(seconds=5),
                    )

        self.assertEqual(loaded, [(turn_id, "checkpoint-1", None, True)])
        self.assertTrue(any("Checkpoint reached." in text for text in error_messages(failure.exception)))

    async def test_history_rollover_keeps_root_visit_and_settles_once(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = SimpleNamespace(saved=[], complete=[], save_answer=[], usage=[], failed=[])
        agent = RolloverAgent()
        runtime = SimpleNamespace(agent=agent, models={MODEL: object()})

        @activity.defn(name="taskonaut_product_drain_checkpoint_v1")
        async def drain(turn_id: str, boundary: str) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_maintenance_boundary_v1")
        async def maintenance(turn_id: str, boundary: str, scope=None) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            parent_workflow_id: str | None = None, check_caller: bool = False,
        ) -> PreparedTurn:
            self.assertEqual(root_visit, ORDINAL)
            self.assertEqual(parent_workflow_id, TurnWorkflow.turn_workflow_id(turn_id))
            self.assertTrue(check_caller)
            return prepared_for(turn_id, root_visit)

        @activity.defn(name="taskonaut_begin_graph_visit_v1")
        async def begin(prepared: PreparedTurn) -> PreparedTurn:
            return prepared

        @activity.defn(name="taskonaut_resume_graph_context_v1")
        async def resume_context(prepared: PreparedTurn) -> PreparedTurn:
            return prepared

        @activity.defn(name="taskonaut_history_limits_v1")
        async def limits() -> HistoryLimits:
            # The next model-request boundary is already over the threshold.
            return HistoryLimits(max_bytes=1, max_events=1)

        @activity.defn(name="taskonaut_keep_computer_alive_v1")
        async def keepalive(scope: RunScope) -> Keepalive:
            return Keepalive(False)

        @activity.defn(name="taskonaut_save_history_checkpoint_v1")
        async def save(checkpoint: AgentCheckpoint) -> CheckpointSave:
            state.saved.append(checkpoint)
            return CheckpointSave(reference="checkpoint-1", deployment_allowed=False)

        @activity.defn(name="taskonaut_load_history_checkpoint_v1")
        async def load(turn_id: str, reference: str, parent_workflow_id: str | None, check_caller: bool) -> AgentCheckpoint:
            self.assertEqual(reference, "checkpoint-1")
            self.assertEqual(parent_workflow_id, TurnWorkflow.turn_workflow_id(turn_id))
            self.assertTrue(check_caller)
            self.assertEqual(len(state.saved), 1)
            return state.saved[0]

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            state.complete.append((scope.graph.visit, output.outcome))
            return False

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save_answer(answer) -> bool:
            state.save_answer.append(answer)
            return True

        @activity.defn(name="taskonaut_graph_usage_v1")
        async def usage(scope: RunScope, conversation: str) -> dict:
            state.usage.append(scope.graph.visit)
            return {"requests": 1}

        @activity.defn(name="taskonaut_save_computer_v1")
        async def save_computer(turn_id: str, reference) -> None:
            state.failed.append("save_computer")

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics=None) -> None:
            state.failed.append(message)

        activities = [
            drain, maintenance, prepare, begin, resume_context, limits, keepalive, save, load, complete,
            save_answer, usage, save_computer, fail,
        ]
        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()

        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-rollover-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue, workflows=[TurnWorkflow, RootTurnParent],
                    activities=activities, max_concurrent_activities=10,
                ):
                    result = await env.client.execute_workflow(
                        RootTurnParent.run, args=[turn_id, ORDINAL],
                        id=TurnWorkflow.turn_workflow_id(turn_id), task_queue=queue,
                        execution_timeout=timedelta(seconds=30),
                    )
                description = await env.client.get_workflow_handle(
                    TurnWorkflow.root_visit_workflow_id(turn_id, ORDINAL),
                ).describe()
                self.assertEqual(description.status, WorkflowExecutionStatus.COMPLETED)

        self.assertEqual(result["status"], "visit_complete")
        self.assertEqual(result["ordinal"], ORDINAL)
        self.assertEqual(state.complete, [(ORDINAL, "done")])
        self.assertEqual(len(state.saved), 1)
        self.assertEqual(agent.runs, 2)
        self.assertEqual(agent.paid_answers, 1)
        self.assertEqual(state.save_answer, [])
        self.assertEqual(state.usage, [])
        self.assertEqual(state.failed, [])
        checkpoint = state.saved[0]
        self.assertEqual(checkpoint.prepared.scope.graph.visit, ORDINAL)
        self.assertIn("paid answer", checkpoint.conversation)

    async def test_foreign_ordinal_is_refused_before_any_effect(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = SimpleNamespace(saved=[], complete=[])
        runtime = SimpleNamespace(agent=RolloverAgent(), models={MODEL: object()})

        @activity.defn(name="taskonaut_product_drain_checkpoint_v1")
        async def drain(turn_id: str, boundary: str) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_maintenance_boundary_v1")
        async def maintenance(turn_id: str, boundary: str, scope=None) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            parent_workflow_id: str | None = None, check_caller: bool = False,
        ) -> PreparedTurn:
            # The retained binding names a different visit than the requested one.
            self.assertEqual(root_visit, ORDINAL)
            self.assertEqual(parent_workflow_id, TurnWorkflow.turn_workflow_id(turn_id))
            self.assertTrue(check_caller)
            return prepared_for(turn_id, ORDINAL + 1)

        @activity.defn(name="taskonaut_begin_graph_visit_v1")
        async def begin(prepared: PreparedTurn) -> PreparedTurn:
            return prepared

        @activity.defn(name="taskonaut_resume_graph_context_v1")
        async def resume_context(prepared: PreparedTurn) -> PreparedTurn:
            return prepared

        @activity.defn(name="taskonaut_history_limits_v1")
        async def limits() -> HistoryLimits:
            return HistoryLimits(max_bytes=1, max_events=1)

        @activity.defn(name="taskonaut_keep_computer_alive_v1")
        async def keepalive(scope: RunScope) -> Keepalive:
            return Keepalive(False)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            state.complete.append(scope.graph.visit)
            return False

        activities = [drain, maintenance, prepare, begin, resume_context, limits, keepalive, complete]
        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()

        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-ordinal-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue, workflows=[TurnWorkflow, RootTurnParent],
                    activities=activities, max_concurrent_activities=10,
                ):
                    with self.assertRaises(WorkflowFailureError) as error:
                        await env.client.execute_workflow(
                            RootTurnParent.run, args=[turn_id, ORDINAL],
                            id=TurnWorkflow.turn_workflow_id(turn_id), task_queue=queue,
                            execution_timeout=timedelta(seconds=30),
                        )

        causes = error_messages(error.exception)
        self.assertTrue(any("saved binding" in message for message in causes), causes)
        self.assertEqual(state.complete, [])
        self.assertEqual(state.saved, [])

    async def test_top_level_root_visit_is_refused_before_work(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = SimpleNamespace(prepared=[], complete=[])
        runtime = SimpleNamespace(agent=RolloverAgent(), models={MODEL: object()})

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            parent_workflow_id: str | None = None, check_caller: bool = False,
        ) -> PreparedTurn:
            state.prepared.append(root_visit)
            return prepared_for(turn_id, root_visit)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            state.complete.append(scope.graph.visit)
            return False

        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-top-level-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue, workflows=[TurnWorkflow],
                    activities=[prepare, complete], max_concurrent_activities=10,
                ):
                    with self.assertRaises(WorkflowFailureError) as error:
                        await env.client.execute_workflow(
                            TurnWorkflow.run, args=[turn_id, None, None, ORDINAL],
                            id=TurnWorkflow.root_visit_workflow_id(turn_id, ORDINAL),
                            task_queue=queue, execution_timeout=timedelta(seconds=30),
                        )

        causes = error_messages(error.exception)
        self.assertTrue(any("canonical turn parent" in message for message in causes), causes)
        self.assertEqual(state.prepared, [])
        self.assertEqual(state.complete, [])

    async def test_foreign_parent_is_refused_before_work(self):
        from test_connector_sandbox import _test_server_download_dir

        from taskonaut import runtime as runtime_module

        turn_id = str(uuid.uuid4())
        state = SimpleNamespace(prepared=[], complete=[])
        runtime = SimpleNamespace(agent=RolloverAgent(), models={MODEL: object()})

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool = False,
            invocation_id: str | None = None, root_visit: int | None = None,
            parent_workflow_id: str | None = None, check_caller: bool = False,
        ) -> PreparedTurn:
            state.prepared.append(root_visit)
            return prepared_for(turn_id, root_visit)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(scope: RunScope, output: NodeResult, conversation: str) -> bool:
            state.complete.append(scope.graph.visit)
            return False

        ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        with patch.object(runtime_module, "_runtime", runtime):
            async with await WorkflowEnvironment.start_time_skipping(
                data_converter=pydantic_data_converter,
                download_dest_dir=_test_server_download_dir(),
            ) as env:
                queue = f"root-foreign-parent-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue,
                    workflows=[TurnWorkflow, RootTurnParent],
                    activities=[prepare, complete], max_concurrent_activities=10,
                ):
                    with self.assertRaises(WorkflowFailureError) as error:
                        await env.client.execute_workflow(
                            RootTurnParent.run, args=[turn_id, ORDINAL],
                            id=f"foreign-turn-{turn_id}", task_queue=queue,
                            execution_timeout=timedelta(seconds=30),
                        )

        causes = error_messages(error.exception)
        self.assertTrue(any("canonical turn parent" in message for message in causes), causes)
        self.assertEqual(state.prepared, [])
        self.assertEqual(state.complete, [])


if __name__ == "__main__":
    unittest.main()
