"""Bounded polling regression tests against the local event inbox."""

import unittest
from unittest.mock import AsyncMock

import test_automation_youtrack_events as fixtures
from fastapi import HTTPException
from sqlalchemy import text
from test_automation_youtrack_events import (
    CREDENTIALS,
    INSTANCE_ONE,
    ONE,
    Binding,
    Cursor,
    FakeConnections,
    issue,
    youtrack_definition,
    youtrack_grant,
)

from taskonaut.product_automation_events import (
    YOUTRACK_CURSOR_BASE,
    YOUTRACK_ENGINE,
    ProductAutomationEvents,
)


class CursorPagingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.YouTrackPollingTests.asyncSetUp
    service = fixtures.YouTrackPollingTests.service
    activate = fixtures.YouTrackPollingTests.activate
    async def setup_source(self, results):
        connections = FakeConnections(
            [youtrack_grant(ONE)], {ONE: INSTANCE_ONE}, CREDENTIALS, {INSTANCE_ONE: results},
        )
        service = self.service(connections)
        service.events = ProductAutomationEvents(service)

        async def page(identity, generation, revision, grant_id, instance_id, trigger, skip, page_size):
            result = await connections.connectors.call(
                "youtrack_issue_search", {"skip": skip, "page_size": page_size}, instance_id=instance_id,
            )
            return {**result, "base_url": "https://youtrack.example.test"}

        service.events._youtrack_page = page
        identity = "a" * 32
        await self.activate(identity, youtrack_definition("0-1"), service, grant=ONE, instance=INSTANCE_ONE)
        async with self.sessions.begin() as db:
            cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
            cursor.last_message_id = 1000 * YOUTRACK_CURSOR_BASE
        return service, connections, identity

    async def test_unordered_pages_keep_activation_floor_and_deduplicate(self):
        def result(arguments):
            skip = arguments["skip"]
            return {
                "items": [issue(f"2-{201 + skip}", 3000 if skip < 3 else 2000)],
                "next_arguments": {"skip": skip + 1} if skip < 3 else None,
            }

        service, _, identity = await self.setup_source(result)
        await service.events._poll_youtrack(identity)
        async with self.sessions() as db:
            cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
            self.assertEqual(cursor.last_message_id, 1000 * YOUTRACK_CURSOR_BASE + 3)
        await service.events._poll_youtrack(identity)
        await service.events._poll_youtrack(identity)
        await service.events._poll_youtrack(identity)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text("SELECT count(*) FROM automation_events")), 4)
            contexts = list(await db.scalars(text("SELECT context FROM automation_events")))
            self.assertTrue(any("2-204" in context for context in contexts))
            self.assertTrue(all(ONE in context for context in contexts))

    async def test_admission_backpressure_retries_same_page(self):
        def result(arguments):
            return {"items": [issue("2-201", 3000), issue("2-202", 2000)], "next_arguments": None}

        service, _, identity = await self.setup_source(result)
        accept = service.events.accept_in
        calls = 0

        async def blocked_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise HTTPException(429)
            if calls == 4:
                raise HTTPException(503)
            return await accept(*args, **kwargs)

        service.events.accept_in = blocked_once
        await service.events._poll_youtrack(identity)
        await service.events._poll_youtrack(identity)
        await service.events._poll_youtrack(identity)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text("SELECT count(*) FROM automation_events")), 2)

    async def test_late_empty_page_cannot_overwrite_cursor(self):
        service, connections, identity = await self.setup_source(lambda args: {})

        async def late(*args, **kwargs):
            async with self.sessions.begin() as db:
                cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
                cursor.last_message_id += 7
            return {"items": [], "next_arguments": None}

        connections.connectors.call = late
        await service.events._poll_youtrack(identity)
        async with self.sessions() as db:
            cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
            self.assertEqual(cursor.last_message_id, 1000 * YOUTRACK_CURSOR_BASE + 7)

    async def test_generation_change_discards_inflight_page(self):
        service, connections, identity = await self.setup_source(lambda args: {})

        async def late(*args, **kwargs):
            async with self.sessions.begin() as db:
                binding = await db.get(Binding, identity)
                binding.generation += 1
            return {"items": [issue("2-201", 2000)], "next_arguments": None}

        connections.connectors.call = late
        await service.events._poll_youtrack(identity)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text("SELECT count(*) FROM automation_events")), 0)
            cursor = await db.get(Cursor, (identity, YOUTRACK_ENGINE))
            self.assertEqual(cursor.last_message_id, 1000 * YOUTRACK_CURSOR_BASE)

    async def test_dispatcher_rotates_and_throttles_sources(self):
        service, _, identity = await self.setup_source(lambda args: {})
        for n in range(1, 12):
            await self.activate(
                f"{n:032x}", youtrack_definition("0-1"), service, grant=ONE, instance=INSTANCE_ONE,
            )
        service.events._poll_youtrack = AsyncMock()
        await service.events.capture_youtrack()
        await service.events.capture_youtrack()
        await service.events.capture_youtrack()
        polled = [call.args[0] for call in service.events._poll_youtrack.call_args_list]
        self.assertEqual(len(polled), 12)
        self.assertEqual(len(set(polled)), 12)
        self.assertIn(identity, polled)
