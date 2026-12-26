"""Model-slot claims verify ownership without a canonical pool checkout."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

from app.database import DatabaseError
from app.model_slots import PostgresModelSlots


class FakeConnection:
    closed = False
    broken = False

    def execute(self, query, params=()):
        class Result:
            def fetchone(inner):
                return (0,)

        return Result()


class FakeDatabase:
    schema = "test"

    def __init__(self):
        self.owner_checks = 0
        self.connects = 0

    def check_owner(self):
        self.owner_checks += 1

    def connect(self):
        self.connects += 1
        raise AssertionError("model-slot claim must not borrow a pooled connection")


class ModelSlotClaimTests(unittest.TestCase):
    def test_claim_zero_capacity_uses_owner_check_without_pool_checkout(self):
        database = FakeDatabase()
        slots = PostgresModelSlots(0, database)
        slots._connection = FakeConnection()
        token = slots._claim("task")
        self.assertIsNotNone(token)
        self.assertEqual(database.owner_checks, 1)
        self.assertEqual(database.connects, 0)
        slots.release(token, counted=False)
        self.assertEqual(slots._permits, {})

    def test_slow_owner_check_does_not_block_release_or_reopen_closed_slots(self):
        database = FakeDatabase()
        slots = PostgresModelSlots(1, database)
        connection = slots._connection = Mock(closed=False, broken=False)
        connection.execute.return_value.fetchone.side_effect = [(0,), (slots._keys[0],), (True,)]
        token = slots._claim("holder")
        started, resume = Event(), Event()

        def delayed_probe():
            started.set()
            self.assertTrue(resume.wait(timeout=5))

        database.check_owner = delayed_probe
        with ThreadPoolExecutor(max_workers=2) as pool:
            waiting = pool.submit(slots._claim, "waiter")
            try:
                self.assertTrue(started.wait(timeout=2))
                pool.submit(slots.release, token, counted=False).result(timeout=2)
                pool.submit(slots.close).result(timeout=2)
                connection.close.assert_called_once_with()
            finally:
                resume.set()
            with self.assertRaises(DatabaseError):
                waiting.result(timeout=2)
        self.assertEqual(slots._permits, {})
        self.assertEqual(database.connects, 0)
