"""Tests for offline replay and cost-bounded live process evaluation."""

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import GraphStep, GraphStepCost, GraphSteps, GraphUsageAttribution
from taskonaut.models import Artifact, Base, Message, Session, Turn, User
from taskonaut.process_evals import (
    EVAL_REPORT_FORMAT,
    EvalAssertion,
    ProcessEvalCase,
    ProcessEvalSuiteReport,
    evaluate_historical_run,
    run_live_eval_suite,
)
from taskonaut.security import Security
from taskonaut.storage import ObjectStore


def _make_step(
    *,
    ordinal: int,
    node_id: str,
    started_at: str,
    finished_at: str,
    operation: str | None = None,
    summary: str | None = None,
    output_data: dict | None = None,
    cost_usd: str | None = None,
) -> GraphStep:
    return GraphStep(
        ordinal=ordinal,
        node_id=node_id,
        node_kind="agent",
        operation=operation,
        started_at=started_at,
        finished_at=finished_at,
        output_digest=None,
        conversation_ref=None,
        next_visit=None,
        model_reservations=1,
        tool_reservations=0,
        inference_requests=1,
        input_tokens=100,
        output_tokens=50,
        cost_usd=cost_usd,
        cost=GraphStepCost(state="complete" if cost_usd else "unknown", known_usd=cost_usd),
        summary=summary,
        output_data=output_data,
        missing=(),
    )


class ProcessEvalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.security = Security(Fernet.generate_key())
        self.objects = ObjectStore(
            SimpleNamespace(data_dir=self.root, artifact_bucket=""),
            self.security,
        )
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        self.owner = User(id="owner-1", username="owner", display_name="Owner", password="scrypt:x:y", role="member")
        self.other = User(id="other-2", username="other", display_name="Other", password="scrypt:x:y", role="member")
        async with self.sessions.begin() as db:
            db.add_all([
                self.owner,
                self.other,
                Session(id="sess-1", owner_id="owner-1", title="Eval", visibility="private", model="m"),
                Turn(
                    id="turn-1",
                    session_id="sess-1",
                    actor_id="owner-1",
                    request_key="rk-1",
                    request_fingerprint="a" * 64,
                    prompt="Implement feature",
                    model="m",
                    status="completed",
                    result="Feature implemented and PR opened.",
                    workflow_id="wf-1",
                    created_at="2026-01-01T10:00:00+00:00",
                    finished_at="2026-01-01T10:00:05+00:00",
                ),
                Message(
                    session_id="sess-1",
                    turn_id="turn-1",
                    role="assistant",
                    content="All checks green.",
                    identity="msg-1",
                ),
            ])

        self._steps_payload = GraphSteps(
            turn_id="turn-1",
            run_id="turn-1",
            steps=(
                _make_step(
                    ordinal=1,
                    node_id="plan",
                    started_at="2026-01-01T10:00:00+00:00",
                    finished_at="2026-01-01T10:00:02+00:00",
                    summary="Planned minimal patch",
                    cost_usd="0.04",
                ),
                _make_step(
                    ordinal=2,
                    node_id="publish",
                    started_at="2026-01-01T10:00:02+00:00",
                    finished_at="2026-01-01T10:00:05+00:00",
                    operation="git.create_pull_request",
                    summary="Opened PR",
                    output_data={"pull_request_url": "https://example.invalid/pr/42"},
                    cost_usd="0.06",
                ),
            ),
            next_after=None,
            usage=GraphUsageAttribution(known_usd="0.10"),
            coverage=("steps",),
            gaps=(),
        )

        async def allowed_session(db, session_id: str, actor: User):
            sess = await db.get(Session, session_id)
            if sess is None or sess.owner_id != actor.id:
                raise PermissionError("Forbidden")
            return sess

        async def steps(db, turn_id: str, *, after: int = 0, limit: int = 50, objects=None, viewer_id=None):
            return self._steps_payload

        self.runtime = SimpleNamespace(
            objects=self.objects,
            database=SimpleNamespace(
                sessions=self.sessions,
                allowed_session=allowed_session,
                graphs=SimpleNamespace(steps=steps),
            ),
        )

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()
        self._tmp.cleanup()

    async def test_offline_evaluate_historical_run_pass(self) -> None:
        result = await evaluate_historical_run(
            self.runtime,
            self.owner,
            "turn-1",
            EvalAssertion(
                expected_status="completed",
                expected_terminal_node="publish",
                max_duration_ms=6000,
                max_cost_usd=Decimal("0.15"),
                forbidden_substrings=("TRACEBACK", "FATAL"),
                required_substrings=("All checks green", "pr/42"),
                min_pr_publications=1,
            ),
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.terminal_node, "publish")
        self.assertEqual(result.duration_ms, 5000)
        self.assertEqual(result.cost_usd, Decimal("0.10"))
        self.assertEqual(result.pr_publications, 1)
        self.assertEqual(result.failures, ())

    async def test_offline_evaluate_historical_run_fail_assertions(self) -> None:
        result = await evaluate_historical_run(
            self.runtime,
            self.owner,
            "turn-1",
            EvalAssertion(
                expected_status="failed",
                expected_terminal_node="review",
                max_duration_ms=1000,
                max_cost_usd=Decimal("0.05"),
                forbidden_substrings=("Opened PR",),
                required_substrings=("NEVER_PRESENT",),
                min_pr_publications=2,
            ),
        )
        self.assertFalse(result.passed)
        failed_names = {item.name for item in result.failures}
        self.assertEqual(
            failed_names,
            {
                "expected_status",
                "expected_terminal_node",
                "max_duration_ms",
                "max_cost_usd",
                "forbidden_substrings",
                "required_substrings",
                "min_pr_publications",
            },
        )

    async def test_offline_evaluate_refuses_non_owner(self) -> None:
        with self.assertRaises(PermissionError):
            await evaluate_historical_run(
                self.runtime,
                self.other,
                "turn-1",
                EvalAssertion(expected_status="completed"),
            )

    async def test_live_eval_suite_rejects_estimated_cost_over_ceiling(self) -> None:
        cases = (
            ProcessEvalCase(
                case_id="c1",
                prompt="First",
                estimated_cost_usd=Decimal("0.60"),
                assertions=EvalAssertion(expected_status="completed"),
            ),
            ProcessEvalCase(
                case_id="c2",
                prompt="Second",
                estimated_cost_usd=Decimal("0.60"),
                assertions=EvalAssertion(expected_status="completed"),
            ),
        )
        called = False

        async def runner(case, remaining):
            nonlocal called
            called = True
            return {"status": "completed"}

        with self.assertRaises(ValueError):
            await run_live_eval_suite(
                self.runtime,
                self.owner,
                "graph-a",
                1,
                cases,
                max_cost_usd=Decimal("1.00"),
                runner=runner,
            )
        self.assertFalse(called)

    async def test_live_eval_suite_stops_mid_suite_when_actual_spend_exceeds_ceiling(self) -> None:
        cases = (
            ProcessEvalCase(
                case_id="c1",
                prompt="First",
                estimated_cost_usd=Decimal("0.20"),
                assertions=EvalAssertion(expected_status="completed"),
            ),
            ProcessEvalCase(
                case_id="c2",
                prompt="Second",
                estimated_cost_usd=Decimal("0.20"),
                assertions=EvalAssertion(expected_status="completed"),
            ),
        )
        executed: list[str] = []

        async def runner(case, remaining):
            executed.append(case.case_id)
            return {
                "turn_id": "turn-1",
                "status": "completed",
                "cost_usd": "0.60",
                "output_text": "ok",
            }

        report = await run_live_eval_suite(
            self.runtime,
            self.owner,
            "graph-a",
            2,
            cases,
            max_cost_usd=Decimal("0.50"),
            runner=runner,
        )
        self.assertEqual(executed, ["c1"])
        self.assertFalse(report.passed)
        self.assertEqual(report.passed_count, 1)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(report.total_cost_usd, Decimal("0.60"))
        self.assertIn("ceiling", (report.results[1].error or "").lower())

    async def test_live_eval_suite_grades_substrings_and_persists_artifact(self) -> None:
        cases = (
            ProcessEvalCase(
                case_id="pass-case",
                prompt="Run happy path",
                estimated_cost_usd=Decimal("0.10"),
                assertions=EvalAssertion(
                    expected_status="completed",
                    expected_terminal_node="done",
                    max_cost_usd=Decimal("0.20"),
                    required_substrings=("VERIFIED",),
                    forbidden_substrings=("LEAK",),
                    min_pr_publications=1,
                ),
            ),
            ProcessEvalCase(
                case_id="fail-case",
                prompt="Trigger leak",
                estimated_cost_usd=Decimal("0.10"),
                assertions=EvalAssertion(
                    expected_status="completed",
                    required_substrings=("VERIFIED",),
                    forbidden_substrings=("LEAK",),
                ),
            ),
        )

        async def runner(case, remaining):
            if case.case_id == "pass-case":
                return {
                    "session_id": "sess-1",
                    "turn_id": "turn-1",
                    "status": "completed",
                    "terminal_node": "done",
                    "duration_ms": 1200,
                    "cost_usd": "0.08",
                    "output_text": "VERIFIED successfully",
                    "pr_publications": 1,
                }
            return {
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "status": "completed",
                "terminal_node": "done",
                "duration_ms": 900,
                "cost_usd": "0.05",
                "output_text": "contains LEAK here",
                "pr_publications": 0,
            }

        report = await run_live_eval_suite(
            self.runtime,
            self.owner,
            "graph-eval",
            3,
            cases,
            max_cost_usd=Decimal("1.00"),
            runner=runner,
            session_id="sess-1",
            persist_turn_id="turn-1",
        )
        self.assertEqual(report.format, EVAL_REPORT_FORMAT)
        self.assertFalse(report.passed)
        self.assertEqual(report.passed_count, 1)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(report.total_cost_usd, Decimal("0.13"))
        self.assertIsNotNone(report.artifact_id)
        self.assertIsNotNone(report.artifact_digest)

        raw = await self.objects.get(report.artifact_digest)
        parsed = ProcessEvalSuiteReport.model_validate_json(raw)
        self.assertEqual(parsed.graph_id, "graph-eval")
        self.assertEqual(parsed.revision, 3)
        self.assertEqual(len(parsed.results), 2)

        async with self.sessions() as db:
            artifact = await db.get(Artifact, report.artifact_id)
        self.assertIsNotNone(artifact)
        self.assertEqual(artifact.digest, report.artifact_digest)
        self.assertEqual(artifact.media_type, "application/json")
        self.assertEqual(json.loads(raw.decode())["format"], EVAL_REPORT_FORMAT)


if __name__ == "__main__":
    unittest.main()
