"""Background wake and stop ownership for app services."""

import asyncio
import unittest
from unittest.mock import AsyncMock

from app.coordinator_handoff import HookInbox
from app.identities import SlackIdentities

from taskonaut.background_stop import pause


class BackgroundLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_finishes_on_either_signal_and_leaves_no_pending_wait(self):
        for signal in ("ready", "stop", "wake", "both", "timeout"):
            with self.subTest(signal=signal):
                stop, wake = asyncio.Event(), asyncio.Event()
                before = asyncio.all_tasks()
                if signal == "ready":
                    wake.set()
                if signal in ("stop", "both"):
                    asyncio.get_running_loop().call_soon(stop.set)
                if signal in ("wake", "both"):
                    asyncio.get_running_loop().call_soon(wake.set)
                async with asyncio.timeout(1):
                    await pause(0 if signal == "timeout" else 30, stop, wake=wake)
                self.assertEqual(asyncio.all_tasks(), before)
                self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_owner_cancellation_wins_over_simultaneous_wake(self):
        waiting = asyncio.Event()

        class Wake(asyncio.Event):
            async def wait(self):
                waiting.set()
                return await super().wait()

        wake = Wake()
        async with asyncio.timeout(1):
            task = asyncio.create_task(pause(30, asyncio.Event(), wake=wake))
            await waiting.wait()
            wake.set()
            asyncio.get_running_loop().call_soon(task.cancel)
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_cancelled_pause_releases_both_waiters(self):
        started = asyncio.Event()
        active = set()

        class TrackedEvent(asyncio.Event):
            async def wait(self):
                active.add(self)
                if len(active) == 2:
                    started.set()
                try:
                    return await super().wait()
                finally:
                    active.remove(self)

        async with asyncio.timeout(2):
            task = asyncio.create_task(pause(30, TrackedEvent(), wake=TrackedEvent()))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(active)

    async def test_identity_watch_runs_immediately_and_wakes_for_another_pass(self):
        identities = SlackIdentities(object(), object(), object(), object(), object(), lambda _a, _b: False)
        synced = asyncio.Event()
        identities.sync_due = AsyncMock(side_effect=synced.set)
        identities.start()
        try:
            async with asyncio.timeout(2):
                await synced.wait()
                synced.clear()
                identities.wake.set()
                await synced.wait()
            self.assertEqual(identities.sync_due.await_count, 2)
        finally:
            await identities.close()
        self.assertTrue(identities.worker.done())

    async def test_hook_inbox_stop_ends_the_wait_without_a_wake(self):
        inbox = HookInbox(object(), object(), list)
        drained = asyncio.Event()
        inbox.drain_one = AsyncMock(side_effect=drained.set)
        inbox.start()
        try:
            async with asyncio.timeout(2):
                await drained.wait()
            inbox.stopping.set()
            async with asyncio.timeout(0.5):
                await inbox.task
        finally:
            await inbox.close()


if __name__ == '__main__':
    unittest.main()
