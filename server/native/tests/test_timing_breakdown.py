"""Tests for content-free step spans, tool classification, and timing breakdowns."""

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai.tools import ToolDefinition
from taskonaut.analytics_service import _performance_step
from taskonaut.performance import (
    SPAN_KIND,
    DispatchRecorder,
    _classify_tool_span,
    span_evidence,
    tool_timing,
)


def _cost(state="complete", known="0.10", priced=1):
    return SimpleNamespace(
        state=state,
        known_usd=known,
        priced_attempts=priced,
        unpriced_attempts=0,
        pending_attempts=0,
        not_dispatched_attempts=0,
    )


def _attempt(started: str, finished: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"attempt-{started}",
        phase="inference",
        status="completed",
        model="model-a",
        response_model=None,
        effort=None,
        started_at=started,
        finished_at=finished,
        input_tokens=10,
        output_tokens=5,
        reasoning_tokens=2,
        cost_usd="0.10",
        cost_status="actual",
        cost_source="gateway",
        reserved_usd=None,
    )


class StepSpanEvidenceTests(unittest.TestCase):
    def test_span_evidence_is_content_free_and_deterministic(self):
        event = span_evidence(
            "sess-1",
            "turn-1",
            visit=3,
            call_id="call-abc",
            category="sandbox",
            started_at="2026-01-01T00:00:01+00:00",
            finished_at="2026-01-01T00:00:03.500000+00:00",
        )
        self.assertEqual(event["kind"], SPAN_KIND)
        self.assertEqual(event["identity"], "performance.v1.step_span:turn-1:3:call-abc")
        payload = json.loads(event["content"])
        self.assertEqual(
            set(payload.keys()),
            {"category", "visit", "call_id", "started_at", "finished_at", "duration_ms"},
        )
        self.assertEqual(payload["category"], "sandbox")
        self.assertEqual(payload["duration_ms"], 2500.0)

    def test_span_evidence_rejects_invalid_category_or_visit(self):
        with self.assertRaises(ValueError):
            span_evidence(
                "sess-1", "turn-1", visit=1, call_id="c1",
                category="unknown",  # type: ignore[arg-type]
                started_at="2026-01-01T00:00:00+00:00",
                finished_at="2026-01-01T00:00:01+00:00",
            )
        with self.assertRaises(ValueError):
            span_evidence(
                "sess-1", "turn-1", visit=-1, call_id="c1",
                category="mcp",
                started_at="2026-01-01T00:00:00+00:00",
                finished_at="2026-01-01T00:00:01+00:00",
            )

class ToolSpanClassificationTests(unittest.TestCase):
    def test_classifies_sandbox_mcp_connector_and_internal_tools(self):
        plain = ToolDefinition(name="shell")
        self.assertEqual(_classify_tool_span("shell", plain), "sandbox")
        self.assertEqual(_classify_tool_span("workspace_exec", plain), "sandbox")
        self.assertIsNone(_classify_tool_span("delegate_task", plain))
        self.assertIsNone(_classify_tool_span("read_plan", plain))

        conn_def = ToolDefinition(
            name="github_list_issues",
            metadata={"taskonaut_connection": {"operation": "github_list_issues"}},
        )
        self.assertEqual(_classify_tool_span("github_list_issues", conn_def), "connector")

        with patch("app.mcp_tools.MCP_NAMES", frozenset({"piping_mcp"})):
            mcp_def = ToolDefinition(
                name="piping_mcp",
                metadata={"taskonaut_connection": {"operation": "piping_mcp"}},
            )
            self.assertEqual(_classify_tool_span("piping_mcp", mcp_def), "mcp")


class ToolTimingTests(unittest.TestCase):
    def setUp(self):
        self.database = SimpleNamespace(dispatch_timings=SimpleNamespace(enqueue=Mock()))
        self.scope = SimpleNamespace(session_id="sess-1", turn_id="turn-1", graph=SimpleNamespace(visit=2))
        self.tool = ToolDefinition(name="shell", metadata={"private": "do-not-store"})

    def test_success_and_failure_enqueue_content_free_spans(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.database.dispatch_timings.enqueue.reset_mock()
                def invoke(failure=failure):
                    with tool_timing(self.database, self.scope, self.tool, "call-1"):
                        self.database.dispatch_timings.enqueue.assert_not_called()
                        if failure:
                            raise ValueError("tool failure")
                if failure:
                    with self.assertRaisesRegex(ValueError, "tool failure"):
                        invoke()
                else:
                    invoke()
                event = self.database.dispatch_timings.enqueue.call_args.args[0]
                self.assertEqual(event["identity"], "performance.v1.step_span:turn-1:2:call-1")
                payload = json.loads(event["content"])
                self.assertEqual(set(payload), {
                    "category", "visit", "call_id", "started_at", "finished_at", "duration_ms",
                })
                self.assertEqual(payload["category"], "sandbox")
                self.assertGreaterEqual(payload["duration_ms"], 0)
                self.assertNotIn("do-not-store", str(event))

    def test_unsupported_and_missing_data_do_not_enqueue(self):
        for tool, call_id in (
            (ToolDefinition(name="read_plan"), "c"), (self.tool, ""), (self.tool, None), (None, "c"),
        ):
            with self.subTest(tool=tool, call_id=call_id), tool_timing(self.database, self.scope, tool, call_id):
                pass
        self.database.dispatch_timings.enqueue.assert_not_called()

    def test_telemetry_failure_does_not_change_tool_result(self):
        self.database.dispatch_timings.enqueue.side_effect = RuntimeError("private telemetry detail")
        with tool_timing(self.database, self.scope, self.tool, "call-1"):
            result = "tool result"
        self.assertEqual(result, "tool result")
        with self.assertRaisesRegex(ValueError, "original failure"), tool_timing(self.database, self.scope, self.tool, "c"):
            raise ValueError("original failure")


class ToolTimingWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_timing_uses_bounded_async_writer(self):
        @asynccontextmanager
        async def begin():
            yield object()

        database = SimpleNamespace(
            sessions=SimpleNamespace(begin=begin), settings=SimpleNamespace(postgres_url=None),
            performance_tasks=set(),
        )
        database.dispatch_timings = DispatchRecorder(database)
        scope = SimpleNamespace(session_id="sess", turn_id="turn", graph=None)
        with patch("taskonaut.performance.write", new=AsyncMock()) as write:
            with tool_timing(database, scope, ToolDefinition(name="shell"), "c"):
                pass
            write.assert_not_awaited()
            await asyncio.gather(*database.performance_tasks)
            self.assertEqual(json.loads(write.await_args.args[1][0]["content"])["visit"], 0)


class TimingBreakdownTests(unittest.TestCase):
    def test_computes_all_categories_without_inventing_zeros(self):
        step = SimpleNamespace(
            ordinal=1,
            node_id="build",
            node_kind="agent",
            operation=None,
            selection=SimpleNamespace(model="model-a", effort="high"),
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:20+00:00",
            output_digest="a" * 64,
            attempts=(_attempt("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:05+00:00"),),
            wait=SimpleNamespace(
                started_at="2026-01-01T00:00:08+00:00",
                ready_at="2026-01-01T00:00:11+00:00",
            ),
            connector_attempts=(
                SimpleNamespace(
                    attempt=1,
                    started_at="2026-01-01T00:00:11+00:00",
                    finished_at="2026-01-01T00:00:12+00:00",
                    retry_at="2026-01-01T00:00:14+00:00",
                    outcome="retry",
                ),
                SimpleNamespace(
                    attempt=2,
                    started_at="2026-01-01T00:00:14+00:00",
                    finished_at="2026-01-01T00:00:16+00:00",
                    retry_at=None,
                    outcome="success",
                ),
            ),
            inference_requests=1,
            attempts_limited=False,
            input_tokens=10,
            output_tokens=5,
            reasoning_tokens=2,
            cost=_cost(),
        )
        spans = [
            {
                "category": "sandbox",
                "started_at": "2026-01-01T00:00:05+00:00",
                "finished_at": "2026-01-01T00:00:08+00:00",
            },
            {
                "category": "mcp",
                "started_at": "2026-01-01T00:00:16+00:00",
                "finished_at": "2026-01-01T00:00:18+00:00",
            },
        ]
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00", spans=spans)
        self.assertEqual(view["duration_ms"], 20_000)
        self.assertEqual(view["model_ms"], 5_000)
        self.assertEqual(view["sandbox_ms"], 3_000)
        self.assertEqual(view["wait_ms"], 3_000)
        self.assertEqual(view["connector_ms"], 5_000)
        self.assertEqual(view["retry_wait_ms"], 2_000)
        self.assertEqual(view["unattributed_ms"], 2_000)
        self.assertEqual(view["other_ms"], 15_000)

    def test_missing_evidence_stays_none(self):
        step = SimpleNamespace(
            ordinal=1,
            node_id="plain",
            node_kind="agent",
            operation=None,
            selection=None,
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:10+00:00",
            output_digest="a" * 64,
            attempts=(),
            inference_requests=0,
            attempts_limited=False,
            input_tokens=None,
            output_tokens=None,
            reasoning_tokens=None,
            cost=_cost("unknown", None, 0),
        )
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00")
        self.assertIsNone(view["sandbox_ms"])
        self.assertIsNone(view["wait_ms"])
        self.assertIsNone(view["connector_ms"])
        self.assertIsNone(view["retry_wait_ms"])
        self.assertEqual(view["unattributed_ms"], 10_000)

    def test_open_wait_and_unreliable_step_end_stay_none(self):
        step = SimpleNamespace(
            ordinal=1,
            node_id="wait-node",
            node_kind="wait",
            operation=None,
            selection=None,
            started_at="2026-01-01T00:00:00+00:00",
            finished_at=None,
            output_digest="b" * 64,
            wait=SimpleNamespace(started_at="2026-01-01T00:00:01+00:00", ready_at=None),
            attempts=(),
            inference_requests=0,
            attempts_limited=False,
            input_tokens=None,
            output_tokens=None,
            reasoning_tokens=None,
            cost=_cost("unknown", None, 0),
        )
        view = _performance_step(step, None, "2026-01-01T00:01:00+00:00")
        self.assertIsNone(view["duration_ms"])
        self.assertIsNone(view["wait_ms"])
        self.assertIsNone(view["unattributed_ms"])
