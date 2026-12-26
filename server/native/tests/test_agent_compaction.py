import unittest
from types import SimpleNamespace

from pydantic_ai import RunContext
from pydantic_ai._compaction_requests import CompactionRequests
from pydantic_ai.capabilities import CompactionModelRequest, CompactionRequest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from taskonaut.agent_graph_runtime import GraphCompaction


class AgentCompactionTests(unittest.IsolatedAsyncioTestCase):
    async def compact(self, alias, window_for_alias, declared=None, profile_window=10000):
        model = TestModel(custom_output_text="a concise summary", profile={"context_window": profile_window})
        graph = None if declared is None else SimpleNamespace(context_tokens=declared, selection=None)
        messages = [
            item
            for _ in range(12)
            for item in (ModelRequest.user_text_prompt("question " * 80), ModelResponse(parts=[TextPart("answer " * 80)]))
        ]
        requests = CompactionRequests()
        ctx = RunContext(deps=SimpleNamespace(model=alias, graph=graph), model=model, usage=RunUsage(),
                         messages=messages, _compaction_requests=requests)
        request = ModelRequestContext(
            model=model, messages=messages, model_settings={"temperature": 0.3},
            model_request_parameters=ModelRequestParameters(),
        )
        compaction = GraphCompaction(
            keep_messages=2, request_settings=lambda ctx: {},
            window_for_alias=window_for_alias,
        )
        # A graph selection is required by the durable summary operation.
        if graph is not None:
            graph.selection = SimpleNamespace(effort=None)
        await compaction.prepare_model_request(ctx, request)
        if requests.requested is None:
            return request
        self.assertEqual(requests.requested.reason, "threshold")
        result = await compaction.compact_history(ctx, CompactionRequest(
            reason="threshold", messages=messages, conversation_request=CompactionModelRequest(
                model=model, settings=request.model_settings, parameters=request.model_request_parameters,
            ),
        ))
        self.assertIsNotNone(result)
        return result

    async def test_selected_alias_controls_builtin_summary_for_root_child_and_ordinary_runs(self):
        windows = {"root": 50000, "child": 1000, "ordinary": 50000}
        seen = []

        def lookup(alias):
            seen.append(alias)
            return windows[alias]

        for alias, declared, expected in (("root", 80000, False), ("child", 80000, True),
                                           ("ordinary", None, False)):
            with self.subTest(alias=alias):
                result = await self.compact(alias, lookup, declared)
                self.assertEqual(len(result.messages) < 24, expected)
        self.assertEqual(seen, ["root", "child", "ordinary"])

    async def test_graph_can_lower_but_not_raise_sdk_window(self):
        lowered = await self.compact("model", None, declared=1000)
        raised = await self.compact("model", None, declared=50000, profile_window=1000)
        native = await self.compact("model", None, profile_window=50000)
        self.assertLess(len(lowered.messages), 24)
        self.assertLess(len(raised.messages), 24)
        self.assertEqual(len(native.messages), 24)
