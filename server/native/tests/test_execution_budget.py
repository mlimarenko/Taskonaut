"""One activity deadline, and a repeated read bounded by what is left of it."""

import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from taskonaut import execution_budget
from taskonaut.agent_graph_contracts import GraphBinding, GraphReference
from taskonaut.contracts import RunScope
from taskonaut.execution import AuthorizedActivity
from taskonaut.model_catalog import ModelSelection
from taskonaut.tools.tool_caller import RetryPolicy, ToolCaller
from temporalio.worker import ExecuteActivityInput

GRAPH = 12345678


def scope(graph: bool) -> RunScope:
    binding = GraphBinding(
        run_id="root-turn", graph=GraphReference(id="graph", revision=1),
        revision_digest="a" * 64, manifest_digest="b" * 64, node_id="agent", visit=1,
        selection=ModelSelection(model="test"), policy_digest="c" * 64,
    ) if graph else None
    return RunScope("session", "turn", "actor", "test", visibility="private", graph=binding)


class SessionContext:
    @asynccontextmanager
    async def begin(self):
        yield SimpleNamespace(get=AsyncMock(return_value=None))

    def __call__(self):
        return self.begin()


def activity(name: str, *, started: datetime | None, start_to_close: timedelta | None):
    return SimpleNamespace(
        activity_type=name, activity_id="activity", attempt=1, workflow_namespace="test",
        workflow_id="workflow", workflow_run_id="run", started_time=started,
        start_to_close_timeout=start_to_close,
    )


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    """The attempt carries the earlier of the graph budget and Temporal's start-to-close."""

    async def run_activity(self, *, info, graph_remaining):
        seen: dict[str, float | None] = {}

        async def probe(_input):
            seen["remaining"] = execution_budget.remaining()
            return "done"

        database = SimpleNamespace(
            authorize_scope=AsyncMock(),
            _authorize_scope=AsyncMock(return_value=([], None, None)),
            graphs=SimpleNamespace(authorize=AsyncMock(return_value=object()),
                                   _remaining_seconds=AsyncMock(return_value=graph_remaining)),
            sessions=SessionContext(),
            tracer=SimpleNamespace(start_as_current_span=lambda *a, **k: None),
        )
        scoped = scope(graph_remaining is not None)
        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=probe), database)
        activity_input = ExecuteActivityInput(fn=probe, args=[scoped], executor=None, headers={})
        with patch("taskonaut.execution.activity.info", return_value=info):
            self.assertEqual(await interceptor.execute_activity(activity_input), "done")
        return seen["remaining"]

    async def test_start_to_close_shortens_the_graph_budget(self):
        remaining = await self.run_activity(
            info=activity("agent__taskonaut__probe__run", started=datetime.now(UTC) - timedelta(seconds=10),
                          start_to_close=timedelta(seconds=30)),
            graph_remaining=120,
        )
        self.assertAlmostEqual(remaining, 20, delta=2)

    async def test_graph_budget_wins_when_it_is_shorter(self):
        remaining = await self.run_activity(
            info=activity("agent__taskonaut__probe__run", started=datetime.now(UTC),
                          start_to_close=timedelta(seconds=300)),
            graph_remaining=5,
        )
        self.assertAlmostEqual(remaining, 5, delta=2)

    async def test_a_missing_start_to_close_creates_no_bound_of_its_own(self):
        remaining = await self.run_activity(
            info=activity("agent__taskonaut__probe__run", started=None, start_to_close=None),
            graph_remaining=5,
        )
        self.assertAlmostEqual(remaining, 5, delta=2)

    async def test_without_a_graph_the_attempt_is_still_bounded(self):
        remaining = await self.run_activity(
            info=activity("agent__taskonaut__probe__run", started=datetime.now(UTC) - timedelta(seconds=10),
                          start_to_close=timedelta(seconds=30)),
            graph_remaining=None,
        )
        self.assertAlmostEqual(remaining, 20, delta=2)

    async def test_no_bound_leaves_the_budget_unknown(self):
        remaining = await self.run_activity(
            info=activity("agent__taskonaut__probe__run", started=None, start_to_close=None),
            graph_remaining=None,
        )
        self.assertIsNone(remaining)


class RetryBudgetTests(unittest.IsolatedAsyncioTestCase):
    """A read is repeated only when the attempt can still finish it."""

    READ = ToolDefinition(name="read", metadata={"annotations": {"readOnlyHint": True}})
    WRITE = ToolDefinition(name="write")

    async def calls(self, tool: ToolDefinition, budget: float | None) -> int:
        count = 0

        async def handler(_args):
            nonlocal count
            count += 1
            raise ConnectionError("synthetic transport failure")

        caller = ToolCaller(RetryPolicy(attempts=3, backoff=timedelta(seconds=0.01)))
        if budget is None:
            with self.assertRaises(ToolFailed):
                await caller.call(ToolCallPart(tool.name, {}), tool, {}, handler)
        else:
            deadline = asyncio.get_running_loop().time() + budget
            async with execution_budget.attempt(deadline):
                with self.assertRaises(ToolFailed):
                    await caller.call(ToolCallPart(tool.name, {}), tool, {}, handler)
        return count

    async def test_read_only_retry_uses_the_remaining_budget(self):
        self.assertEqual(await self.calls(self.READ, 30), 3)

    async def test_exhausted_budget_does_not_repeat_a_read(self):
        self.assertEqual(await self.calls(self.READ, 0.5), 1)

    async def test_a_write_is_never_repeated(self):
        self.assertEqual(await self.calls(self.WRITE, 30), 1)

    async def test_an_unknown_budget_keeps_the_previous_retry(self):
        self.assertEqual(await self.calls(self.READ, None), 3)

    async def test_a_hung_read_is_bounded_even_with_an_unknown_budget(self):
        async def handler(_args):
            await asyncio.sleep(5)

        caller = ToolCaller(RetryPolicy(attempts=1, backoff=timedelta(seconds=0)))
        with patch("taskonaut.tools.tool_caller.TOOL_CALL_TIMEOUT_SECONDS", 0.05), self.assertRaises(ToolFailed):
            await caller.call(ToolCallPart(self.READ.name, {}), self.READ, {}, handler)

    async def test_once_only_read_outlives_generic_timeout_and_is_not_retried(self):
        calls = 0

        async def handler(_args):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.04)
            raise ConnectionError("dispatched")

        caller = ToolCaller(RetryPolicy(attempts=3, backoff=timedelta(0)))
        with (
            patch("taskonaut.tools.tool_caller.TOOL_CALL_TIMEOUT_SECONDS", 0.01),
            self.assertRaisesRegex(ToolFailed, "ConnectionError"),
        ):
            await caller.call(ToolCallPart(self.READ.name, {}), self.READ, {}, handler, once_only=True)
        self.assertEqual(calls, 1)

    async def test_once_only_read_respects_absolute_deadline(self):
        caller = ToolCaller(RetryPolicy(attempts=3, backoff=timedelta(0)))
        async def wait(_):
            await asyncio.sleep(1)

        handler = AsyncMock(side_effect=wait)
        async with execution_budget.attempt(asyncio.get_running_loop().time() + 0.02):
            with self.assertRaises(ToolFailed):
                await caller.call(ToolCallPart(self.READ.name, {}), self.READ, {}, handler, once_only=True)
        self.assertEqual(handler.await_count, 1)
