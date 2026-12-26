"""Recovery stays inside one SDK event activity and verifies its receipt."""

import asyncio
import sqlite3
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai_harness.step_persistence import StepEvent
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ExecuteActivityInput

from taskonaut.execution import AuthorizedActivity
from taskonaut.stores import VerifiedSqliteStepStore, recovery_append
from taskonaut.worker_capacity import STEP_APPEND_ACTIVITY, CapacityOutbound


def event(**changes):
    return replace(StepEvent(run_id="run", kind="run_started", step_index=0,
                             idempotency_key="0:0:run_started:"), **changes)


class RoutingTests(unittest.TestCase):
    def test_only_exact_append_gets_two_attempts(self):
        downstream = SimpleNamespace(start_activity=lambda value: value)
        interceptor = CapacityOutbound(downstream)
        base = SimpleNamespace(activity=STEP_APPEND_ACTIVITY, args=(), task_queue="other",
                               retry_policy=RetryPolicy(maximum_attempts=1))
        # replace() requires the actual dataclass; a minimal stand-in gives the
        # interceptor the same immutable field behavior.
        from dataclasses import make_dataclass

        cls = make_dataclass("Input", [(k, object) for k in vars(base)])
        with patch("taskonaut.worker_capacity.workflow.info", return_value=SimpleNamespace(task_queue="queue")):
            for name in (STEP_APPEND_ACTIVITY, STEP_APPEND_ACTIVITY + "_other",
                         "agent__taskonaut__model_request", "agent__taskonaut__toolset__x__call_tool",
                         "agent__taskonaut_acceptance_review__capability__step_persistence__append_event"):
                result = interceptor.start_activity(cls(**{**vars(base), "activity": name}))
                self.assertEqual(result.retry_policy.maximum_attempts, 2 if name == STEP_APPEND_ACTIVITY else 1)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.store = VerifiedSqliteStepStore(connection=self.connection)
        self.info = replace(ActivityEnvironment.default_info(), activity_type=STEP_APPEND_ACTIVITY,
                            attempt=2, scheduled_time=datetime.now(UTC),
                            started_time=datetime.now(UTC), schedule_to_close_timeout=timedelta(seconds=30),
                            start_to_close_timeout=timedelta(seconds=30))

    async def asyncTearDown(self):
        self.connection.close()

    async def run_append(self, handler, info=None):
        async def call(value):
            return await handler(value)
        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=call), None)
        input = ExecuteActivityInput(fn=handler, args=[], executor=None, headers={})
        with patch("taskonaut.execution.activity.info", return_value=info or self.info):
            return await interceptor.execute_activity(input)

    async def test_lost_ack_and_new_append(self):
        original = event()
        await self.store.append_event(original)

        async def handler(_):
            await self.store.append_event(replace(original, timestamp=datetime.now(UTC)))
            return "ok"

        self.assertEqual(await self.run_append(handler), "ok")
        self.assertEqual(len(await self.store.list_events(run_id="run")), 1)
        async def new_handler(_):
            await self.store.append_event(event(idempotency_key="next"))
        await self.run_append(new_handler)
        self.assertEqual(len(await self.store.list_events(run_id="run")), 2)

    async def test_conflict_and_missing_receipt_fail_closed(self):
        await self.store.append_event(event())

        async def conflict(_):
            await self.store.append_event(event(error="different"))

        with self.assertRaises(ApplicationError) as caught:
            await self.run_append(conflict)
        self.assertTrue(caught.exception.non_retryable)
        async def append(_):
            await self.store.append_event(event())

        with patch.object(self.store, "list_events", new=AsyncMock(return_value=[])), self.assertRaises(ApplicationError):
            await self.run_append(append)

    async def test_missing_key_and_missing_append_fail_closed(self):
        async def append(_):
            await self.store.append_event(event(idempotency_key=""))

        with self.assertRaises(ApplicationError):
            await self.run_append(append)
        with self.assertRaises(ApplicationError):
            await self.run_append(AsyncMock())

    async def test_rejection_is_nonretryable_on_first_attempt(self):
        async def reject(_):
            raise PermissionError("rejected")

        with self.assertRaises(ApplicationError) as caught:
            await self.run_append(reject, replace(self.info, attempt=1))
        self.assertTrue(caught.exception.non_retryable)

    async def test_first_attempt_never_reads_back(self):
        async def append(_):
            await self.store.append_event(event())

        with patch.object(self.store, "list_events", new=AsyncMock(side_effect=AssertionError)):
            await self.run_append(append, replace(self.info, attempt=1))

    async def test_duplicate_append_in_one_attempt_is_rejected(self):
        async def append_twice(_):
            await self.store.append_event(event())
            await self.store.append_event(event())

        with self.assertRaises(ApplicationError):
            await self.run_append(append_twice)

    async def test_deadline_and_cancellation(self):
        entered = asyncio.Event()

        async def wait(_):
            entered.set()
            await asyncio.Event().wait()

        expired = replace(self.info, scheduled_time=datetime.now(UTC) - timedelta(seconds=31))
        with self.assertRaises(ApplicationError):
            await self.run_append(wait, expired)
        self.assertFalse(entered.is_set())
        delayed = replace(self.info, scheduled_time=datetime.now(UTC) - timedelta(seconds=29.95))
        with self.assertRaises(ApplicationError):
            await self.run_append(wait, delayed)
        self.assertTrue(entered.is_set())
        entered.clear()
        task = asyncio.create_task(self.run_append(wait))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(recovery_append.get())
