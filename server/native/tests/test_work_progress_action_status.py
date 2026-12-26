"""Work-progress list and action detail share one retained-outcome status."""

import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.step_persistence import StepEvent

from taskonaut import work_progress
from taskonaut.product_identity import ProductAuthorityBusy
from taskonaut.work_progress import WorkProgress, tools

RUN = "turn-1"
T0 = datetime(2026, 10, 30, 19, 22, tzinfo=UTC)
MISSING_FAILURE = "a relative /api/files link is not an accepted HTTP(S) workspace link"


def started(call_id: str, name: str = "attach_link") -> StepEvent:
    return StepEvent(run_id=RUN, kind="tool_call_started", step_index=1, tool_call_id=call_id,
                     tool_name=name, timestamp=T0)


def completed(call_id: str, name: str) -> StepEvent:
    return StepEvent(run_id=RUN, kind="tool_call_completed", step_index=1, tool_call_id=call_id,
                     tool_name=name, timestamp=T0)


def snapshot(*returns) -> SimpleNamespace:
    """One own-run model response calling each id, then the retained returns."""
    calls = [ToolCallPart(name, {"url": "/api/files/x"}, tool_call_id=call_id) for call_id, name, _ in returns]
    parts = [ret for _, _, ret in returns if ret is not None]
    return SimpleNamespace(messages=[ModelResponse(parts=calls, run_id=RUN), ModelRequest(parts=parts)])


class WorkProgressStatusTests(unittest.IsolatedAsyncioTestCase):
    def runtime(self, saved):
        async def latest_snapshot(*, run_id, include_interrupted):
            return saved
        return SimpleNamespace(stores=SimpleNamespace(steps=SimpleNamespace(latest_snapshot=latest_snapshot)),
                               product_connections=None)

    async def list_status(self, saved, events):
        async def read_events(_self, _turn_id):
            return events
        async def no_delegates(*_args, **_kwargs):
            return [], False
        async def no_messages(*_args):
            return []
        async def no_lineage(*_args, **_kwargs):
            return [], False
        turn = SimpleNamespace(id=RUN, status="completed", session_id="session", actor_id="actor")
        with patch.object(WorkProgress, "_events", read_events), \
                patch.object(WorkProgress, "_delegated", no_delegates), \
                patch.object(work_progress, "turn_progress", no_messages), \
                patch.object(work_progress, "run_lineage", no_lineage), \
                patch.object(work_progress, "agent_labels", no_messages), \
                patch.object(work_progress, "progress_secrets", lambda *_: []):
            view = await WorkProgress(self.runtime(saved)).read(turn)
        return {item["id"]: item for item in view["tools"]}

    async def detail_status(self, saved, events, call_id):
        async def read_events(_runtime, _turn_id):
            return events
        async def no_attempts(*_args):
            return []
        turn = SimpleNamespace(id=RUN, status="completed", session_id="session", actor_id="actor")
        with patch.object(work_progress, "turn_events", read_events), \
                patch.object(work_progress, "failed_attempts", no_attempts), \
                patch.object(work_progress, "progress_secrets", lambda *_: []):
            result, _ = await WorkProgress(self.runtime(saved)).action(turn, call_id, None)
        return result["status"]

    async def test_retained_tool_failure_without_finish_is_failed_in_list_and_detail(self):
        events = [started("failed-call")]
        saved = snapshot(("failed-call", "attach_link", ToolReturnPart(
            outcome="retried", content=MISSING_FAILURE, tool_name="attach_link", tool_call_id="failed-call")))
        item = (await self.list_status(saved, events))["failed-call"]
        self.assertEqual((item["status"], item["finished_at"]), ("failed", None))
        self.assertEqual(await self.detail_status(saved, events, "failed-call"), "failed")

    async def test_unknown_outcome_stays_interrupted_and_recorded_completion_stays_completed(self):
        events = [started("lost-call"), started("done-call", "read_file"), completed("done-call", "read_file")]
        saved = snapshot(
            ("lost-call", "attach_link", None),
            ("done-call", "read_file", ToolReturnPart("read_file", "ok", tool_call_id="done-call")),
        )
        items = await self.list_status(saved, events)
        self.assertEqual((items["lost-call"]["status"], items["lost-call"]["finished_at"]), ("interrupted", None))
        self.assertEqual(items["done-call"]["status"], "completed")
        self.assertEqual(await self.detail_status(saved, events, "lost-call"), "interrupted")
        self.assertEqual(await self.detail_status(saved, events, "done-call"), "completed")

    async def test_non_terminal_call_stays_running(self):
        items, _ = tools([started("live-call")], terminal=False, secrets=[])
        self.assertEqual(items[0]["status"], "running")


class SavedHostActionListTests(unittest.IsolatedAsyncioTestCase):
    """A saved deterministic host call enters the existing action list once."""

    def runtime(self, references, available):
        @asynccontextmanager
        async def sessions():
            async def execute(_query):
                return [(RUN, RUN, 1)]
            yield SimpleNamespace(execute=execute)

        async def saved_host_calls(_db, _turn_id):
            return tuple(references)

        async def available_ids(_turn, action_ids):
            return {key: "2026-11-28T04:00:00+00:00" for key in action_ids if key in available}

        async def authorized(_turn, _reader, grant_ids):
            return grant_ids

        async def latest_snapshot(**_kwargs):
            return None

        database = SimpleNamespace(
            graphs=SimpleNamespace(saved_host_calls=saved_host_calls),
            sessions=sessions,
        )
        return SimpleNamespace(
            database=database,
            product_connections=SimpleNamespace(source_captures=SimpleNamespace(
                available=available_ids, list_authorized_grants=authorized)),
            stores=SimpleNamespace(steps=SimpleNamespace(latest_snapshot=latest_snapshot)),
        )

    async def read(self, runtime, events=()):
        async def read_events(_self, _turn_id):
            return list(events)

        async def no_delegates(*_args, **_kwargs):
            return [], False

        async def no_messages(*_args):
            return []

        async def no_lineage(*_args, **_kwargs):
            return [], False

        turn = SimpleNamespace(id=RUN, status="completed", session_id="session", actor_id="actor")
        with patch.object(WorkProgress, "_events", read_events), \
                patch.object(WorkProgress, "_delegated", no_delegates), \
                patch.object(work_progress, "turn_progress", no_messages), \
                patch.object(work_progress, "run_lineage", no_lineage), \
                patch.object(work_progress, "agent_labels", no_messages), \
                patch.object(work_progress, "progress_secrets", lambda *_: []):
            return await WorkProgress(runtime).read(turn, reader=SimpleNamespace(id="actor"))

    async def test_saved_host_call_is_listed_after_reload_with_its_exact_id(self):
        references = [
            SimpleNamespace(action_id="visit_1", name="gitlab_grant_repository_file", grant_id="grant"),
            SimpleNamespace(action_id="visit_2", name="gitlab_grant_repository_file", grant_id="grant"),
        ]
        view = await self.read(self.runtime(references, {"visit_1"}), [started("current-call")])
        self.assertEqual([item["id"] for item in view["tools"]], ["current-call", "visit_1"])
        listed = next(item for item in view["tools"] if item["id"] == "visit_1")
        self.assertEqual((listed["status"], listed["name"]), ("completed", "gitlab_grant_repository_file"))
        self.assertEqual((listed["source_turn_id"], listed["source_step_ordinal"]), (RUN, 1))

    async def test_call_without_a_committed_capture_is_not_offered(self):
        references = [SimpleNamespace(action_id="visit_1", name="gitlab_grant_repository_file", grant_id="grant")]
        view = await self.read(self.runtime(references, set()))
        self.assertEqual(view["tools"], [])

    async def test_only_confirmed_own_visit_events_are_linked(self):
        def event(call_id, run_id, name="read_file"):
            return StepEvent(run_id=run_id, kind="tool_call_started", step_index=1,
                             tool_call_id=call_id, tool_name=name, timestamp=T0)

        view = await self.read(self.runtime([], set()), [
            event("normal", f"{RUN}:visit:1"),
            event("segmented", f"{RUN}:visit:1:segment:2"),
            event("missing", f"{RUN}:visit:2"),
            event("foreign", "other:visit:1"),
            event("legacy", RUN),
            event("collision", f"{RUN}:visit:1"),
            event("collision", f"{RUN}:visit:1:segment:2"),
            event("name-collision", f"{RUN}:visit:1"),
            event("name-collision", f"{RUN}:visit:1", "other_tool"),
        ])
        items = {item["id"]: item for item in view["tools"]}
        for call_id in ("normal", "segmented"):
            self.assertEqual((items[call_id]["source_turn_id"], items[call_id]["source_step_ordinal"]), (RUN, 1))
        for call_id in ("missing", "foreign", "legacy", "collision", "name-collision"):
            self.assertEqual((items[call_id]["source_turn_id"], items[call_id]["source_step_ordinal"]), (None, None))

    async def test_event_and_saved_id_collision_is_not_linked(self):
        references = [SimpleNamespace(action_id="visit_1", name="read_file", grant_id="grant")]
        event = StepEvent(run_id=f"{RUN}:visit:1", kind="tool_call_started", step_index=1,
                          tool_call_id="visit_1", tool_name="read_file", timestamp=T0)
        view = await self.read(self.runtime(references, {"visit_1"}), [event])
        self.assertEqual(len(view["tools"]), 1)
        self.assertIsNone(view["tools"][0]["source_turn_id"])
        self.assertIsNone(view["tools"][0]["source_step_ordinal"])

    async def test_detail_keeps_confirmed_segment_and_payload(self):
        run_id = f"{RUN}:visit:1:segment:2"
        event = StepEvent(run_id=run_id, kind="tool_call_completed", step_index=1,
                          tool_call_id="call", tool_name="read_file", timestamp=T0)
        runtime = self.runtime([], set())
        async def latest_snapshot(**_kwargs):
            return SimpleNamespace(messages=[
                ModelResponse(parts=[ToolCallPart("read_file", {"path": "example"}, tool_call_id="call")],
                              run_id=run_id),
                ModelRequest(parts=[ToolReturnPart("read_file", "result", tool_call_id="call")]),
            ])
        runtime.stores.steps.latest_snapshot = latest_snapshot
        runtime.product_connections = None
        turn = SimpleNamespace(id=RUN, status="completed", session_id="session", actor_id="actor")
        with patch.object(WorkProgress, "_events", return_value=[event]), \
                patch.object(work_progress, "progress_secrets", lambda *_: []):
            result, session = await WorkProgress(runtime).action(turn, "call", None)
        from taskonaut.api_views import WorkActionDetail
        validated = WorkActionDetail.model_validate(result)
        self.assertEqual((validated.source_turn_id, validated.source_step_ordinal), (RUN, 1))
        self.assertEqual((session, result["status"], result["output"]), ("session", "completed", "result"))

    async def test_busy_saved_source_fence_preserves_ordinary_progress(self):
        references = [SimpleNamespace(action_id="visit_1", name="sonarqube_grant_project_status", grant_id="grant")]
        for busy_at in (1, 2):
            with self.subTest(busy_at=busy_at):
                runtime = self.runtime(references, {"visit_1"})
                calls = 0

                async def authorize(_turn, _reader, ids, *, fail_on=busy_at):
                    nonlocal calls
                    calls += 1
                    if calls == fail_on:
                        raise ProductAuthorityBusy("Account access is busy.")
                    return ids

                runtime.product_connections.source_captures.list_authorized_grants = authorize
                view = await self.read(runtime, [started("ordinary")])
                self.assertEqual(calls, busy_at)
                self.assertEqual([tool["id"] for tool in view["tools"]], ["ordinary"])

    async def test_blocked_discovery_cannot_hold_the_progress_response(self):
        references = [SimpleNamespace(action_id="visit_1", name="sonarqube_grant_project_status", grant_id="grant")]
        runtime = self.runtime(references, {"visit_1"})
        finished = asyncio.Event()

        async def blocked(*_args):
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()

        runtime.product_connections.source_captures.list_authorized_grants = blocked
        with patch.object(work_progress, "SAVED_ACTIONS_TIMEOUT", 0):
            view = await asyncio.wait_for(self.read(runtime, [started("ordinary")]), timeout=2)
        self.assertTrue(finished.is_set())
        self.assertEqual([tool["id"] for tool in view["tools"]], ["ordinary"])

    async def test_waits_are_truncated_after_numeric_ordering(self):
        references = [SimpleNamespace(action_id=f"wait_1_{number}", name="gitlab_grant_repository_file",
                                      grant_id="grant")
                      for number in range(1, 101)]
        view = await self.read(self.runtime(references, {ref.action_id for ref in references}))
        self.assertTrue(view["tools_limited"])
        self.assertEqual([item["id"] for item in view["tools"]],
                         [f"wait_1_{number}" for number in range(21, 101)])


if __name__ == "__main__":
    unittest.main()
