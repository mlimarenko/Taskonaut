import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import Agent
from pydantic_ai._agent_graph import CallToolsNode, ModelRequestNode, drain_node_event_stream
from pydantic_ai.capabilities import CombinedCapability
from pydantic_ai.durable_exec.temporal import TemporalDurability
from pydantic_ai.exceptions import OutputTokenLimitExceeded
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
)
from pydantic_ai.models import CompletedStreamedResponse, ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.result import AgentStream
from pydantic_ai.tools import RunContext
from pydantic_ai.usage import RequestUsage, RunUsage
from temporalio.exceptions import ApplicationError

from taskonaut.agent import make_durability
from taskonaut.computer_startup import OnDemandDurability
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.workflow import TurnWorkflow


def thinking(index, content=None, **kwargs):
    return PartDeltaEvent(index=index, delta=ThinkingPartDelta(content_delta=content, **kwargs))


class ReplayNode(ModelRequestNode):
    def __init__(self, stream):
        super().__init__(ModelRequest(parts=[]))
        self.test_stream = stream

    @asynccontextmanager
    async def stream(self, ctx):
        yield self.test_stream


async def drain(events, response):
    parameters = ModelRequestParameters()
    raw = CompletedStreamedResponse(response, model_request_parameters=parameters, replay_events=events)
    capability = CombinedCapability([])
    ctx = RunContext(deps=None, model=None, usage=RunUsage(), root_capability=capability, run_id="root")
    stream = AgentStream(
        _raw_stream_response=raw, _output_schema=None, _model_request_parameters=parameters,
        _output_validators=[], _run_ctx=ctx, _usage_limits=None, _tool_manager=None,
        _root_capability=capability,
    )
    await drain_node_event_stream(ReplayNode(stream), None)
    return raw.get(), raw._parts_manager.get_parts()


class StreamReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_production_durability_paths_use_replay_boundary(self):
        settings = SimpleNamespace(model_timeout_seconds=10)
        self.assertIsInstance(make_durability(settings, {}, computer=False), TemporalDurability)
        self.assertIsInstance(make_durability(settings, {}, computer=True), OnDemandDurability)

    async def test_bound_model_and_compaction_operations_have_one_attempt(self):
        settings = SimpleNamespace(model_timeout_seconds=10)
        for computer in (False, True):
            durability = make_durability(settings, {}, computer=computer)
            self.assertEqual(durability._model_activity_config["retry_policy"].maximum_attempts, 1)
            self.assertEqual(durability.activity_config["retry_policy"].maximum_attempts, 1)
        agent = Agent(TestModel(), name="attempt", deps_type=RunScope, capabilities=[
            make_durability(settings, {}, computer=False),
        ])
        bound = next(cap for cap in agent._root_capability.capabilities if isinstance(cap, TemporalDurability))
        for operation in (bound._bound_model_operations.request, bound._bound_model_operations.request_stream,
                          bound._bound_model_operations.compact_messages):
            self.assertEqual(operation._config["retry_policy"].maximum_attempts, 1)

    async def test_completed_response_keeps_distinct_signed_parts(self):
        parts = [ThinkingPart("a", signature="signed"), ThinkingPart("b", provider_name="provider"),
                 ToolCallPart(tool_name="first", args="{}", tool_call_id="a"),
                 ToolCallPart(tool_name="second", args="{}", tool_call_id="b")]
        response = ModelResponse(parts=parts)
        replayed, replayed_parts = await drain(True, response)
        self.assertEqual(replayed, response)
        self.assertEqual(replayed_parts, parts)

    async def test_long_tool_arguments_preserve_sdk_result_and_public_stream(self):
        from taskonaut.live_events import root_events

        async def public(events, workflow_public_events):
            async def stream():
                for event in events:
                    yield event

            ctx = SimpleNamespace(
                run_id="root", run_step=1,
                deps=SimpleNamespace(root_run_id="root", turn_id="turn",
                                     workflow_public_events=workflow_public_events),
            )
            return [event async for event in root_events(ctx, stream())]

        for count in (6963, 3170):
            chunks = ["x"] * (count - 1) + ['"}']
            call_id = "repeated-call-id"
            start = PartStartEvent(index=0, part=ToolCallPart(
                tool_name="final_result", args='{"answer":"', tool_call_id=call_id,
            ))
            part = ToolCallPart(tool_name="final_result", args='{"answer":"' + "".join(chunks),
                                tool_call_id=call_id)
            end = PartEndEvent(index=0, part=part)
            events = [start] + [PartDeltaEvent(index=0, delta=ToolCallPartDelta(
                args_delta=chunk, tool_call_id=call_id,
            )) for chunk in chunks] + [end]
            response = ModelResponse(parts=[part], usage=RequestUsage(input_tokens=12, output_tokens=34))
            before, before_parts = await drain(events, response)
            after, after_parts = await drain(True, response)
            self.assertEqual(before, after)
            self.assertEqual(before_parts, after_parts)
            self.assertEqual(after_parts, [part])
            for workflow_public_events in (False, True):
                self.assertEqual(await public(events, workflow_public_events),
                                 await public([PartStartEvent(index=0, part=part), end], workflow_public_events))

    async def test_length_failure_after_replay_without_dispatch(self):
        chunks = [str(i) for i in range(8191)]
        content = "abc" + "".join(chunks)
        part = ThinkingPart(content)
        response = ModelResponse(parts=[part], finish_reason="length", state="complete",
                                 usage=RequestUsage(input_tokens=12, output_tokens=34))
        events = ([PartStartEvent(index=0, part=ThinkingPart("abc"))]
                  + [thinking(0, chunk) for chunk in chunks]
                  + [PartEndEvent(index=0, part=part)])
        before, before_parts = await drain(events, response)
        after, after_parts = await drain(True, response)
        self.assertEqual(before, after)
        self.assertEqual(before_parts, after_parts)
        self.assertEqual(after_parts, [part])

        node = CallToolsNode(after)
        ctx = SimpleNamespace(deps=SimpleNamespace(output_schema=object(), run_submission=None, failed_tool_nodes={}),
                              state=SimpleNamespace(last_max_tokens=None))
        with self.assertRaises(OutputTokenLimitExceeded):
            async for _ in node._run_stream(ctx):
                self.fail("A truncated thinking-only response must not dispatch a tool or retry")

        calls = []

        async def execute(name, *args, **kwargs):
            calls.append((name, kwargs.get("args")))
            if name == "taskonaut_prepare_turn_v1":
                return PreparedTurn(
                    scope=RunScope(session_id="session", turn_id="turn", actor_id="actor",
                                   model="fixture", acceptance_review_id="review"),
                    prompt="synthetic",
                )
            if name == "taskonaut_product_drain_checkpoint_v1":
                return SimpleNamespace(paused=False)
            if name == "taskonaut_keep_computer_alive_v1":
                return SimpleNamespace(active=False)
            if name in {"taskonaut_history_limits_v1", "taskonaut_preserve_failed_workspace_v1",
                        "taskonaut_fail_turn_v1"}:
                return None
            self.fail(f"Unexpected activity: {name}")

        class FixtureRun:
            def __aiter__(self):
                return self.run()

            async def run(self):
                await drain(True, response)
                async for event in CallToolsNode(response)._run_stream(ctx):
                    yield event

        @asynccontextmanager
        async def fixture_iteration(*args, **kwargs):
            yield FixtureRun()

        fixture_agent = SimpleNamespace(iter=fixture_iteration)
        runtime = SimpleNamespace(acceptance_agent=fixture_agent, models={"fixture": object()})
        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.current", return_value=runtime),
            self.assertRaises(ApplicationError) as failed,
        ):
            await TurnWorkflow("turn").run_visit("turn")
        self.assertEqual(failed.exception.type, "OutputTokenLimitExceeded")
        self.assertTrue(failed.exception.non_retryable)
        self.assertIsInstance(failed.exception.__cause__, OutputTokenLimitExceeded)
        names = [name for name, _ in calls]
        self.assertEqual(names.count("taskonaut_fail_turn_v1"), 1)
        failure_args = next(args for name, args in calls if name == "taskonaut_fail_turn_v1")
        self.assertEqual(failure_args[0], "turn")
        self.assertEqual(failure_args[2]["exception_chain"], [{"type": "OutputTokenLimitExceeded"}])
        self.assertNotIn("taskonaut_save_answer_v1", names)
        self.assertFalse(any("model" in name or "tool" in name for name in names))


if __name__ == "__main__":
    unittest.main()
