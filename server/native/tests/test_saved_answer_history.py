import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from temporalio.api.enums.v1 import ContinueAsNewInitiator, EventType
from temporalio.api.history.v1 import HistoryEvent
from temporalio.client import WorkflowExecutionStatus

from taskonaut.answer_settlement import answer_fingerprint
from taskonaut.contracts import CompletedTurn, RunScope
from taskonaut.saved_answer_history import verified_saved_answer
from taskonaut.security import Security
from taskonaut.storage import encrypted_converter


class HistoryClient:
    def __init__(self, converter, events):
        self.data_converter = converter
        self.events = events
        self.description = SimpleNamespace(
            id="taskonaut-turn-turn", run_id="run", status=WorkflowExecutionStatus.COMPLETED,
            raw_info=SimpleNamespace(first_run_id="run"), history_length=len(events),
        )
        self.runs = {"run": self}

    def get_workflow_handle(self, workflow_id, *, run_id=None):
        assert workflow_id == self.description.id
        return self if run_id is None else self.runs[run_id]

    async def describe(self):
        return self.description

    async def fetch_history_events(self, *, page_size):
        for event in self.events:
            yield event


class SavedAnswerHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.security = Security(Fernet.generate_key())
        self.converter = encrypted_converter(
            self.security, SimpleNamespace(settings=SimpleNamespace(compress_temporal_payloads=False)),
        )
        self.scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="model")
        self.result = CompletedTurn(
            self.scope, "conversation", "answer", None, {"requests": 2}, checkpoint_workspace=True,
        )
        self.turn = SimpleNamespace(
            id="turn", session_id="session", actor_id="actor", workflow_id="taskonaut-turn-turn",
            status="completed", result_accepted=True, result=self.security.seal("answer"),
            conversation=self.security.seal("conversation"), usage=json.dumps({"requests": 2}),
            result_fingerprint=self.fingerprint(self.result),
        )
        start = HistoryEvent(event_id=1, event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED)
        start.workflow_execution_started_event_attributes.first_execution_run_id = "run"
        start.workflow_execution_started_event_attributes.original_execution_run_id = "run"
        start.workflow_execution_started_event_attributes.attempt = 1
        start.workflow_execution_started_event_attributes.workflow_type.name = "TaskonautPydanticTurnV1"
        scheduled = HistoryEvent(event_id=2, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
        scheduled.activity_task_scheduled_event_attributes.activity_type.name = "taskonaut_save_answer_v1"
        scheduled.activity_task_scheduled_event_attributes.input.payloads.extend(
            await self.converter.encode([self.result])
        )
        completed = HistoryEvent(event_id=3, event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED)
        completed.activity_task_completed_event_attributes.scheduled_event_id = 2
        completed.activity_task_completed_event_attributes.result.payloads.extend(
            await self.converter.encode([True])
        )
        end = HistoryEvent(event_id=4, event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED)
        self.client = HistoryClient(self.converter, [start, scheduled, completed, end])

    @staticmethod
    def fingerprint(result):
        return answer_fingerprint(
            result.scope, conversation=result.conversation, output=result.output,
            workspace=result.workspace, usage=result.usage, deferred=result.deferred,
            checkpoint_workspace=result.checkpoint_workspace,
        )

    async def replace_result(self, result):
        payloads = self.client.events[1].activity_task_scheduled_event_attributes.input.payloads
        del payloads[:]
        payloads.extend(await self.converter.encode([result]))

    def make_chain(self, predecessors=("first", "middle")):
        ids = (*predecessors, "run")
        first = ids[0]
        self.client.description.raw_info.first_run_id = first
        final_start = self.client.events[0].workflow_execution_started_event_attributes
        final_start.first_execution_run_id = first
        final_start.continued_execution_run_id = ids[-2]
        final_start.initiator = ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
        final_start.input.Clear()
        final_start.input.payloads.add(data=ids[-2].encode())
        for index, run_id in enumerate(predecessors):
            start = HistoryEvent(event_id=1, event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED)
            attrs = start.workflow_execution_started_event_attributes
            attrs.workflow_type.name = "TaskonautPydanticTurnV1"
            attrs.first_execution_run_id = first
            attrs.original_execution_run_id = run_id
            attrs.attempt = 1
            if index:
                attrs.continued_execution_run_id = ids[index - 1]
                attrs.initiator = ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
                attrs.input.payloads.add(data=ids[index - 1].encode())
            task = HistoryEvent(event_id=2, event_type=EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED)
            close = HistoryEvent(event_id=3, event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW)
            close_attrs = close.workflow_execution_continued_as_new_event_attributes
            close_attrs.new_execution_run_id = ids[index + 1]
            close_attrs.workflow_task_completed_event_id = 2
            close_attrs.workflow_type.name = "TaskonautPydanticTurnV1"
            close_attrs.input.payloads.add(data=run_id.encode())
            previous = HistoryClient(self.converter, [start, task, close])
            previous.description.run_id = run_id
            previous.description.raw_info.first_run_id = first
            previous.description.status = WorkflowExecutionStatus.CONTINUED_AS_NEW
            self.client.runs[run_id] = previous

    async def test_valid_encrypted_history_and_legacy_fingerprint_bytes(self):
        receipt = await verified_saved_answer(self.client, self.security, self.turn, "run")
        self.assertEqual(receipt, {
            "turn_id": "turn", "session_id": "session", "actor_id": "actor", "run_id": "run",
            "scheduled_event_id": 2, "completed_event_id": 3,
            "answer_fingerprint": self.turn.result_fingerprint,
        })
        deferred_scope = replace(self.scope, background_delegation=True, background_agents=["agent"])
        deferred = replace(self.result, scope=deferred_scope, deferred=True)
        legacy = {"conversation": "conversation", "output": "answer", "workspace": None,
                  "usage": {"requests": 2}, "deferred": True, "checkpoint_workspace": True,
                  "background_agents": ["agent"]}
        self.assertEqual(self.fingerprint(deferred), hashlib.sha256(
            json.dumps(legacy, sort_keys=True).encode()).hexdigest())

    async def test_plan_resume_requires_the_same_turn_receipt_and_run(self):
        self.turn.workflow_id = self.client.description.id = "taskonaut-plan-resume-turn"
        self.turn.request_fingerprint = "original"
        receipt = SimpleNamespace(
            kind="plan_resume", identity="plan-resume:turn", turn_id="turn", session_id="session",
            content=self.security.seal({"workflow": "taskonaut-turn-turn", "fingerprint": "original"}),
        )
        args = self.client, self.security, self.turn
        with self.assertRaises(PermissionError):
            await verified_saved_answer(*args, "run")
        with self.assertRaises(PermissionError):
            await verified_saved_answer(*args, "other", recovery=receipt)
        self.assertEqual((await verified_saved_answer(*args, "run", recovery=receipt))["turn_id"], "turn")
        receipt.session_id = "other"
        with self.assertRaises(PermissionError):
            await verified_saved_answer(*args, "run", recovery=receipt)

    async def test_wrong_run_and_chain_identity(self):
        for attribute, value in (("run_id", "other"), ("status", WorkflowExecutionStatus.RUNNING)):
            with self.subTest(attribute=attribute):
                original = getattr(self.client.description, attribute)
                setattr(self.client.description, attribute, value)
                with self.assertRaises(PermissionError):
                    await verified_saved_answer(self.client, self.security, self.turn, "run")
                setattr(self.client.description, attribute, original)
        self.client.events[0].workflow_execution_started_event_attributes.original_execution_run_id = "old"
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_continuation_reset_and_non_current_run(self):
        start = self.client.events[0].workflow_execution_started_event_attributes
        for field in ("first_execution_run_id", "original_execution_run_id", "continued_execution_run_id"):
            original = getattr(start, field)
            setattr(start, field, "other")
            with self.subTest(field=field), self.assertRaises(PermissionError):
                await verified_saved_answer(self.client, self.security, self.turn, "run")
            setattr(start, field, original)
        self.client.description.raw_info.first_run_id = "other"
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_deferred_approval_workspace_and_substitution(self):
        for result in (
            replace(self.result, deferred=True),
            replace(self.result, workspace={"provider": "runner"}),
            replace(self.result, scope=replace(self.scope, actor_id="other")),
            replace(self.result, scope=replace(self.scope, session_id="other")),
            replace(self.result, scope=replace(self.scope, turn_id="other")),
            replace(self.result, output="substitution"),
            replace(self.result, conversation="substitution"),
            replace(self.result, usage={"requests": 3}),
        ):
            with self.subTest(result=result):
                await self.replace_result(result)
                with self.assertRaises(PermissionError):
                    await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_bad_fingerprint_and_unaccepted_turn(self):
        for field, value in (("result_fingerprint", "incorrect"), ("result_accepted", False),
                             ("status", "waiting")):
            with self.subTest(field=field):
                original = getattr(self.turn, field)
                setattr(self.turn, field, value)
                with self.assertRaises(PermissionError):
                    await verified_saved_answer(self.client, self.security, self.turn, "run")
                setattr(self.turn, field, original)

    async def test_ambiguous_events_and_acknowledgment(self):
        events = self.client.events
        duplicate = HistoryEvent()
        duplicate.CopyFrom(events[1])
        duplicate.event_id = 4
        events.insert(3, duplicate)
        events[-1].event_id = 5
        self.client.description.history_length = 5
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")
        events.pop(3)
        events[-1].event_id = 4
        self.client.description.history_length = 4
        payloads = events[2].activity_task_completed_event_attributes.result.payloads
        del payloads[:]
        payloads.extend(await self.converter.encode([1]))
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_duplicate_completion_failure_and_timeout(self):
        events = self.client.events
        for event_type, attribute in (
            (EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED, "activity_task_completed_event_attributes"),
            (EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED, "activity_task_failed_event_attributes"),
            (EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT, "activity_task_timed_out_event_attributes"),
        ):
            extra = HistoryEvent(event_id=4, event_type=event_type)
            getattr(extra, attribute).scheduled_event_id = 2
            events.insert(3, extra)
            events[-1].event_id = 5
            self.client.description.history_length = 5
            with self.subTest(event_type=event_type), self.assertRaises(PermissionError):
                await verified_saved_answer(self.client, self.security, self.turn, "run")
            events.pop(3)
            events[-1].event_id = 4
            self.client.description.history_length = 4

    async def test_valid_continued_chains(self):
        for predecessors in (("first",), ("first", "middle", "third")):
            with self.subTest(predecessors=predecessors):
                self.make_chain(predecessors)
                receipt = await verified_saved_answer(self.client, self.security, self.turn, "run")
                self.assertEqual((receipt["run_id"], receipt["scheduled_event_id"],
                                  receipt["completed_event_id"]), ("run", 2, 3))
                close = self.client.runs[predecessors[-1]].events[-1]
                close.workflow_execution_continued_as_new_event_attributes.initiator = (
                    ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_WORKFLOW
                )
                await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_reject_continuation_input_and_task_substitution(self):
        self.make_chain()
        middle = self.client.runs["middle"]
        close = middle.events[-1].workflow_execution_continued_as_new_event_attributes
        start = self.client.events[0].workflow_execution_started_event_attributes
        for obj in (close, start):
            original = type(obj.input)()
            original.CopyFrom(obj.input)
            for value in (None, b"substituted"):
                obj.input.Clear()
                if value is not None:
                    obj.input.payloads.add(data=value)
                with self.subTest(obj=type(obj).__name__, value=value), self.assertRaises(PermissionError):
                    await verified_saved_answer(self.client, self.security, self.turn, "run")
            obj.input.CopyFrom(original)
        close.input.Clear()
        start.input.Clear()
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")
        close.input.payloads.add(data=b"middle")
        start.input.payloads.add(data=b"middle")
        task = middle.events[1]
        task.event_type = EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_reject_broken_continuation_chain(self):
        self.make_chain()
        middle = self.client.runs["middle"]
        first = self.client.runs["first"]
        final_start = self.client.events[0].workflow_execution_started_event_attributes
        middle_start = middle.events[0].workflow_execution_started_event_attributes
        middle_close = middle.events[-1].workflow_execution_continued_as_new_event_attributes
        first_start = first.events[0].workflow_execution_started_event_attributes
        cases = (
            (middle_close, "new_execution_run_id", "other"),
            (middle_close, "initiator", ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_RETRY),
            (middle_close, "initiator", ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_CRON_SCHEDULE),
            (middle_close, "workflow_task_completed_event_id", 0),
            (middle_close, "workflow_task_completed_event_id", 1),
            (middle_close, "workflow_task_completed_event_id", 3),
            (middle_start, "initiator", ContinueAsNewInitiator.CONTINUE_AS_NEW_INITIATOR_RETRY),
            (middle_start, "original_execution_run_id", "other"),
            (middle_start, "first_execution_run_id", "other"),
            (middle_start, "continued_execution_run_id", "run"),
            (middle_start, "attempt", 2),
            (first_start, "continued_execution_run_id", "other"),
            (final_start, "workflow_id", "other"),
            (middle.description, "status", WorkflowExecutionStatus.COMPLETED),
            (middle.description, "history_length", 4),
        )
        for obj, field, value in cases:
            original = getattr(obj, field)
            setattr(obj, field, value)
            with self.subTest(field=field, value=value), self.assertRaises(PermissionError):
                await verified_saved_answer(self.client, self.security, self.turn, "run")
            setattr(obj, field, original)

    async def test_reject_answer_in_predecessor_and_duplicate_ids(self):
        self.make_chain()
        middle = self.client.runs["middle"]
        schedule = HistoryEvent()
        schedule.CopyFrom(self.client.events[1])
        schedule.event_id = 3
        middle.events.insert(2, schedule)
        middle.events[-1].event_id = 4
        middle.description.history_length = 4
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")
        middle.events.pop(2)
        middle.events[-1].event_id = 1
        middle.description.history_length = 3
        with self.assertRaises(PermissionError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")

    async def test_current_rechecked_after_history(self):
        self.make_chain()
        current = self.client
        original = current.describe
        calls = 0

        async def changed():
            nonlocal calls
            calls += 1
            if calls == 3:
                current.description.run_id = "replaced"
            return await original()

        current.describe = changed
        with self.assertRaises(PermissionError):
            await verified_saved_answer(current, self.security, self.turn, "run")

    async def test_chain_bounds_and_cancellation(self):
        self.make_chain()
        for name, value in (("MAX_HISTORY_RUNS", 2), ("MAX_HISTORY_EVENTS", 7),
                            ("MAX_HISTORY_BYTES", 1)):
            with (self.subTest(name=name), patch(f"taskonaut.saved_answer_history.{name}", value),
                  self.assertRaises(PermissionError)):
                await verified_saved_answer(self.client, self.security, self.turn, "run")

        async def canceled():
            raise asyncio.CancelledError

        self.client.describe = canceled
        with self.assertRaises(asyncio.CancelledError):
            await verified_saved_answer(self.client, self.security, self.turn, "run")


if __name__ == "__main__":
    unittest.main()
