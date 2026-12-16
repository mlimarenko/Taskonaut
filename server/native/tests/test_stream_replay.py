import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import Agent
from pydantic_ai._agent_graph import CallToolsNode, ModelRequestNode, drain_node_event_stream
from pydantic_ai.capabilities import CombinedCapability
from pydantic_ai.durable_exec._utils import StreamedActivityResult
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPartDelta,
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
from taskonaut.live_events import StreamReplayDurability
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
    ctx = RunContext(deps=None, model=None, usage=RunUsage(), root_capability=capability)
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
        self.assertIsInstance(make_durability(settings, {}, computer=False), StreamReplayDurability)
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
        bound = next(cap for cap in agent._root_capability.capabilities if isinstance(cap, StreamReplayDurability))
        for operation in (bound._bound_model_operations.request, bound._bound_model_operations.request_stream,
                          bound._bound_model_operations.compact_messages):
            self.assertEqual(operation._config["retry_policy"].maximum_attempts, 1)

    async def test_mixed_and_short_streams_preserve_boundaries(self):
        first = thinking(0, "a")
        one = thinking(0, "b")
        signed = thinking(0, "c", signature_delta="sig")
        provider = thinking(0, "d", provider_name="provider", provider_details={"key": "value"})
        index = thinking(1, "e")
        text = PartDeltaEvent(index=0, delta=TextPartDelta("text"))
        events = [first, one, signed, provider, index, text, thinking(0, "f")]
        response = ModelResponse(parts=[ThinkingPart("abcdef")], usage=RequestUsage(input_tokens=2))
        result = StreamedActivityResult(response=response, events=events)
        for cls in (StreamReplayDurability, OnDemandDurability):
            loaded = await cls()._load_streamed_activity_result(result, ModelRequestParameters())
            self.assertIs(loaded.response, response)
            self.assertEqual(len(loaded.events), 6)
            self.assertEqual(loaded.events[0], thinking(0, "ab"))
            self.assertEqual(loaded.events[1:], events[2:])
            self.assertEqual(result.events, events)
            single = await cls()._load_streamed_activity_result(
                StreamedActivityResult(response=response, events=[first]), ModelRequestParameters(),
            )
            self.assertIs(single.events[0], first)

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
            original = StreamedActivityResult(response=response, events=events)
            before, before_parts = await drain(events, response)
            for cls in (StreamReplayDurability, OnDemandDurability):
                with self.subTest(count=count, durability=cls.__name__):
                    loaded = await cls()._load_streamed_activity_result(original, ModelRequestParameters())
                    self.assertIs(loaded.response, response)
                    self.assertEqual(len(loaded.events), 3)
                    self.assertIs(loaded.events[0], start)
                    self.assertIs(loaded.events[-1], end)
                    self.assertEqual(loaded.events[1], PartDeltaEvent(index=0, delta=ToolCallPartDelta(
                        args_delta="".join(chunks), tool_call_id=call_id,
                    )))
                    after, after_parts = await drain(loaded.events, loaded.response)
                    self.assertEqual(before, after)
                    self.assertEqual(before_parts, after_parts)
                    self.assertEqual(after_parts, [part])
                    for workflow_public_events in (False, True):
                        self.assertEqual(await public(events, workflow_public_events),
                                         await public(loaded.events, workflow_public_events))
                    self.assertEqual(len(original.events), count + 2)
                    self.assertEqual([event.delta.args_delta for event in events[1:-1]], chunks)

    async def test_tool_argument_incompatibilities_and_boundaries(self):
        def arguments(value, *, index=0, call_id="call", **kwargs):
            return PartDeltaEvent(index=index, delta=ToolCallPartDelta(
                args_delta=value, tool_call_id=call_id, **kwargs,
            ))

        part = ToolCallPart(tool_name="final_result", args="{}", tool_call_id="call")
        barriers = [
            arguments("x", index=1), arguments("x", call_id="other"),
            arguments("x", call_id=None), arguments("x", call_id=""),
            arguments("x", tool_name_delta="name"), arguments({"answer": "x"}), arguments(None),
            thinking(0, "thinking"), PartDeltaEvent(index=0, delta=TextPartDelta("text")),
            PartStartEvent(index=0, part=part), PartEndEvent(index=0, part=part),
        ]
        response = ModelResponse(parts=[part])
        for cls in (StreamReplayDurability, OnDemandDurability):
            for barrier in barriers:
                with self.subTest(durability=cls.__name__, barrier=barrier):
                    deltas = [arguments(value) for value in ("a", "b", "c", "d")]
                    events = [*deltas[:2], barrier, *deltas[2:]]
                    original = StreamedActivityResult(response=response, events=events)
                    loaded = await cls()._load_streamed_activity_result(original, ModelRequestParameters())
                    self.assertEqual(loaded.events, [arguments("ab"), barrier, arguments("cd")])
                    self.assertIs(loaded.events[1], barrier)
                    self.assertEqual([event.delta.args_delta for event in deltas], ["a", "b", "c", "d"])
                    self.assertEqual(original.events, events)
            single = arguments("one")
            loaded = await cls()._load_streamed_activity_result(
                StreamedActivityResult(response=response, events=[single]), ModelRequestParameters(),
            )
            self.assertIs(loaded.events[0], single)

    async def test_length_failure_after_replay_without_dispatch(self):
        chunks = [str(i) for i in range(8191)]
        content = "abc" + "".join(chunks)
        part = ThinkingPart(content)
        response = ModelResponse(parts=[part], finish_reason="length", state="complete",
                                 usage=RequestUsage(input_tokens=12, output_tokens=34))
        events = ([PartStartEvent(index=0, part=ThinkingPart("abc"))]
                  + [thinking(0, chunk) for chunk in chunks]
                  + [PartEndEvent(index=0, part=part)])
        original = StreamedActivityResult(response=response, events=events)
        before, before_parts = await drain(events, response)
        loaded = await StreamReplayDurability()._load_streamed_activity_result(original, ModelRequestParameters())
        after, after_parts = await drain(loaded.events, loaded.response)
        self.assertEqual(before, after)
        self.assertEqual(before_parts, after_parts)
        self.assertEqual(after_parts, [part])
        self.assertIs(loaded.response, response)
        self.assertEqual(len(loaded.events), 3)
        self.assertEqual(loaded.events[1].delta.content_delta, content[3:])

        node = CallToolsNode(after)
        ctx = SimpleNamespace(deps=SimpleNamespace(output_schema=object()),
                              state=SimpleNamespace(last_max_tokens=None))
        with self.assertRaises(UnexpectedModelBehavior):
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
                await drain(loaded.events, loaded.response)
                async for event in CallToolsNode(loaded.response)._run_stream(ctx):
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
        self.assertEqual(failed.exception.type, "UnexpectedModelBehavior")
        self.assertTrue(failed.exception.non_retryable)
        self.assertIsInstance(failed.exception.__cause__, UnexpectedModelBehavior)
        names = [name for name, _ in calls]
        self.assertEqual(names.count("taskonaut_fail_turn_v1"), 1)
        failure_args = next(args for name, args in calls if name == "taskonaut_fail_turn_v1")
        self.assertEqual(failure_args[0], "turn")
        self.assertEqual(failure_args[2]["exception_chain"], [{"type": "UnexpectedModelBehavior"}])
        self.assertNotIn("taskonaut_save_answer_v1", names)
        self.assertFalse(any("model" in name or "tool" in name for name in names))


if __name__ == "__main__":
    unittest.main()
