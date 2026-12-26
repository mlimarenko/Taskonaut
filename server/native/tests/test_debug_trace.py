"""Debug trace exports every node/segment of a turn without duplicates or leaks."""

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.step_persistence import ContinuableSnapshot
from sqlalchemy import event as sql_event

from taskonaut.database import Database
from taskonaut.debug_trace import debug_trace
from taskonaut.models import Base, Event, Message, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings

T0 = datetime(2026, 12, 15, 13, 50, tzinfo=UTC)


class FakeSteps:
    def __init__(self, snapshots, runs):
        self.snapshots = snapshots
        self.runs = set(runs)
        self.reads = []

    async def latest_snapshot(self, *, run_id, include_interrupted=False):
        self.reads.append(run_id)
        value = self.snapshots.get(run_id)
        if isinstance(value, Exception):
            raise value
        return value

    async def get_run(self, *, run_id):
        return object() if run_id in self.runs else None


def response(run_id, timestamp, text="", *parts, input_tokens=0, output_tokens=0):
    return ModelResponse(
        parts=[TextPart(text), *parts],
        run_id=run_id,
        timestamp=timestamp,
        usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def snapshot(run_id, step_index, timestamp, messages, conversation_id="conversation"):
    return ContinuableSnapshot(
        run_id=run_id,
        step_index=step_index,
        timestamp=timestamp,
        conversation_id=conversation_id,
        messages=messages,
    )


class DebugTraceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="debug-trace-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        self.security = Security(Fernet.generate_key())
        self.database = Database(settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.owner = User(id="owner", username="owner", display_name="Owner", password="unused")
        self.teammate = User(id="teammate", username="teammate", display_name="Teammate", password="unused")
        async with self.database.sessions.begin() as db:
            db.add_all([self.owner, self.teammate])
            await db.flush()
            db.add(Session(
                id="session", owner_id="owner", model="test", visibility="shared", title="Trace session",
            ))
            await db.flush()
            db.add(Turn(
                id="turn-1", session_id="session", actor_id="owner", model="test",
                request_key="request", request_fingerprint="request", prompt="Task",
                workflow_id="turn-1", status="failed", created_at=T0.isoformat(),
            ))
            await db.flush()
            db.add(Message(
                session_id="session", turn_id="turn-1", author_id="owner", role="user",
                content=self.security.seal("Task from requester"), created_at=T0.isoformat(),
                identity="user:turn-1",
            ))

    async def add_history(self, events, snapshots, runs):
        async with self.database.sessions.begin() as db:
            for index, (kind, run_id) in enumerate(events):
                db.add(Event(
                    session_id="session", turn_id="turn-1", kind=kind,
                    identity=f"{kind}:{index}",
                    content=self.security.seal({"run_id": run_id}),
                ))
        steps = FakeSteps(snapshots, runs)
        runtime = SimpleNamespace(database=self.database, security=self.security,
                                  stores=SimpleNamespace(steps=steps))
        return runtime, steps

    async def test_source_lookup_is_batched_for_trace_and_pull_request_discovery(self):
        from taskonaut.pull_requests import PullRequestService

        runtime, _ = await self.add_history([], {}, [])
        async with self.database.sessions.begin() as db:
            for index in range(99):
                db.add(Message(
                    session_id="session", turn_id="turn-1", author_id="owner", role="user",
                    identity=f"mention:{index}", created_at=T0.isoformat(),
                    content=self.security.seal(f"https://github.com/example/project/pull/{1 + index % 20}"),
                ))
        reads = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            if "taskonaut_message_sources" in statement:
                reads.append(statement)

        engine = self.database.engine.sync_engine
        sql_event.listen(engine, "before_cursor_execute", capture)
        self.addCleanup(sql_event.remove, engine, "before_cursor_execute", capture)
        discovered = await PullRequestService(runtime).discover(["session"])
        self.assertEqual({row["url"] for row in discovered["session"]}, {
            f"https://github.com/example/project/pull/{index}" for index in range(1, 21)
        })
        self.assertEqual(len(reads), 1)
        reads.clear()
        await debug_trace(runtime, self.owner, "session")
        self.assertEqual(len(reads), 1)

    async def test_combines_graph_nodes_and_segments_without_duplicates_or_private_payloads(self):
        visit1 = "turn-1:visit:1"
        visit2 = "turn-1:visit:2"
        visit2_segment = "turn-1:visit:2:segment:1"
        visit3 = "turn-1:visit:3"
        intake = response(
            visit1, T0 + timedelta(seconds=1), "intake answer",
            ToolCallPart("search", {"query": "x"}, tool_call_id="call-1"),
            input_tokens=10, output_tokens=2,
        )
        intake_result = ModelRequest(
            parts=[ToolReturnPart("search", "intake result", tool_call_id="call-1")],
            run_id=visit1, timestamp=T0 + timedelta(seconds=2),
        )
        prepare_early = response(
            visit2, T0 + timedelta(seconds=3), "prepare started",
            ToolCallPart("read_file", {"path": "a.py"}, tool_call_id="call-2"),
            input_tokens=20, output_tokens=3,
        )
        prepare_result = ModelRequest(
            parts=[ToolReturnPart("read_file", "prepared content", tool_call_id="call-2")],
            run_id=visit2, timestamp=T0 + timedelta(seconds=4),
        )
        prepare_final = response(
            visit2_segment, T0 + timedelta(seconds=5), "prepare done",
            input_tokens=30, output_tokens=4,
        )
        implement = response(
            visit3, T0 + timedelta(seconds=6), "implement done",
            ToolCallPart("credentials_read", {"secret": "private-argument"},
                         tool_call_id="call-3"),
            input_tokens=40, output_tokens=5,
        )
        implement_result = ModelRequest(
            parts=[ToolReturnPart("credentials_read", "private-payload", tool_call_id="call-3")],
            run_id=visit3, timestamp=T0 + timedelta(seconds=7),
        )
        # Same conversation id for two visits of one node must not merge visits.
        # The repeated segment message in visit3 must not duplicate its step.
        snapshots = {
            visit1: snapshot(visit1, 1, T0 + timedelta(seconds=2), [
                ModelRequest(parts=[UserPromptPart("intake prompt")], run_id=visit1,
                             timestamp=T0 + timedelta(seconds=1)),
                intake, intake_result,
            ], conversation_id="conversation-intake"),
            visit2: snapshot(visit2, 1, T0 + timedelta(seconds=3), [
                prepare_early,
            ], conversation_id="conversation-node"),
            visit2_segment: snapshot(visit2_segment, 2, T0 + timedelta(seconds=5), [
                prepare_early, prepare_result, prepare_final,
            ], conversation_id="conversation-node"),
            visit3: snapshot(visit3, 1, T0 + timedelta(seconds=7), [
                prepare_final, implement, implement_result,
            ], conversation_id="conversation-node"),
        }
        runtime, _steps = await self.add_history(
            [("graph_visit", visit1), ("graph_visit", visit2),
             ("history_segment", visit2_segment), ("graph_visit", visit3)],
            snapshots, [visit1, visit2, visit2_segment, visit3],
        )

        trace = await debug_trace(runtime, self.owner, "session")
        agent_steps = [step for step in trace["steps"] if step["source"] == "agent"]
        self.assertEqual(
            [(step["message"], step["extra"]["run_id"]) for step in agent_steps],
            [
                ("intake answer", visit1),
                ("prepare started", visit2),
                ("prepare done", visit2_segment),
                ("implement done", visit3),
            ],
        )
        self.assertEqual(trace["final_metrics"]["total_prompt_tokens"], 100)
        self.assertEqual(trace["final_metrics"]["total_completion_tokens"], 14)
        self.assertFalse(trace["extra"]["history_partial"])
        self.assertNotIn("Partial history", trace["notes"])

        results = {
            result["source_call_id"]: result
            for step in agent_steps for result in step.get("observation", {}).get("results", [])
        }
        self.assertEqual(results["call-1"]["content"], "intake result")
        self.assertEqual(results["call-2"]["content"], "prepared content")
        self.assertTrue(results["call-3"]["extra"]["redacted"])
        serialized = json.dumps(trace)
        self.assertNotIn("private-argument", serialized)
        self.assertNotIn("private-payload", serialized)
        private_call = next(
            call for step in agent_steps for call in step.get("tool_calls", [])
            if call["tool_call_id"] == "call-3"
        )
        self.assertEqual(private_call["extra"], {"redacted": True})

    async def test_labels_partial_when_a_registered_run_has_no_snapshot(self):
        visit1 = "turn-1:visit:1"
        visit2 = "turn-1:visit:2"
        snapshots = {
            visit1: snapshot(visit1, 1, T0 + timedelta(seconds=1), [
                response(visit1, T0 + timedelta(seconds=1), "visible"),
            ]),
        }
        runtime, _steps = await self.add_history(
            [("graph_visit", visit1), ("graph_visit", visit2)],
            snapshots, [visit1, visit2],
        )

        trace = await debug_trace(runtime, self.owner, "session")
        self.assertEqual(
            [step["message"] for step in trace["steps"] if step["source"] == "agent"],
            ["visible"],
        )
        self.assertTrue(trace["extra"]["history_partial"])
        self.assertIn("Partial history", trace["notes"])

    async def test_unreadable_visit_does_not_hide_a_later_response(self):
        first, second = "turn-1:visit:1", "turn-1:visit:2"
        runtime, _ = await self.add_history(
            [("graph_visit", first), ("graph_visit", second)],
            {first: ValueError("private decode diagnostic"),
             second: snapshot(second, 1, T0, [response(second, T0, "later answer")])},
            [first, second],
        )
        trace = await debug_trace(runtime, self.owner, "session")
        self.assertTrue(trace["extra"]["history_partial"])
        self.assertEqual([s["message"] for s in trace["steps"] if s["source"] == "agent"], ["later answer"])
        self.assertNotIn("private decode diagnostic", json.dumps(trace))

    async def test_labels_partial_when_only_the_saved_assistant_message_remains(self):
        async with self.database.sessions.begin() as db:
            db.add(Message(
                session_id="session", turn_id="turn-1", author_id="owner", role="assistant",
                content=self.security.seal("Saved answer"), created_at=T0.isoformat(),
                identity="assistant:turn-1",
            ))
        runtime = SimpleNamespace(
            database=self.database, security=self.security,
            stores=SimpleNamespace(steps=FakeSteps({}, set())),
        )

        trace = await debug_trace(runtime, self.owner, "session")
        agent, = [step for step in trace["steps"] if step["source"] == "agent"]
        self.assertEqual(agent["message"], "Saved answer")
        self.assertTrue(trace["extra"]["history_partial"])
        self.assertIn("Partial history", trace["notes"])

    async def test_does_not_read_foreign_turn_history(self):
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="turn-2", session_id="session", actor_id="teammate", model="test",
                request_key="request-2", request_fingerprint="request-2", prompt="Other",
                workflow_id="turn-2", status="completed",
                created_at=(T0 + timedelta(seconds=10)).isoformat(),
            ))
            await db.flush()
            db.add(Message(
                session_id="session", turn_id="turn-2", author_id="teammate", role="assistant",
                content=self.security.seal("Private teammate answer"),
                created_at=(T0 + timedelta(seconds=11)).isoformat(),
                identity="assistant:turn-2",
            ))
        async with self.database.sessions.begin() as db:
            db.add(Event(
                session_id="session", turn_id="turn-2", kind="graph_visit",
                identity="graph_visit:foreign",
                content=self.security.seal({"run_id": "turn-2:visit:1"}),
            ))
        # Only the requester's own turn may reach the step store.
        steps = FakeSteps(
            {"turn-2:visit:1": snapshot("turn-2:visit:1", 1, T0, [
                response("turn-2:visit:1", T0, "must stay hidden"),
            ])},
            {"turn-2:visit:1"},
        )
        runtime = SimpleNamespace(
            database=self.database, security=self.security,
            stores=SimpleNamespace(steps=steps),
        )

        trace = await debug_trace(runtime, self.owner, "session")
        self.assertNotIn("turn-2:visit:1", steps.reads)
        self.assertEqual(trace["extra"]["private_activity_omitted_turns"], 1)
        foreign = next(step for step in trace["steps"] if step["source"] == "agent")
        self.assertEqual(foreign["extra"], {"details_hidden": True})
        self.assertEqual(foreign["message"], "Private teammate answer")


if __name__ == "__main__":
    unittest.main()
