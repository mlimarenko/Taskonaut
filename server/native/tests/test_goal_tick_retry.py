"""A fresh goal's first admission retries in a new transaction, then blocks once."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from fastapi import HTTPException

from taskonaut.goals import Goals, _GoalAuthorizationRace


class _Transaction:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *error):
        return False


class _Database:
    def __init__(self):
        self.sessions = SimpleNamespace(begin=lambda: _Transaction(self))


class _Goal:
    status = "active"


class _FencedDatabase(_Database):
    def __init__(self):
        super().__init__()
        self.blocked = []

    async def get(self, model, identity):
        return _Goal()

    async def execute(self, statement):
        return None

    async def refresh(self, value):
        return None


def _goals(database):
    goals = object.__new__(Goals)
    goals.database = database
    goals.change = lambda goal, status, reason=None: database.blocked.append((status, reason))
    return goals


class GoalTickRetryTests(IsolatedAsyncioTestCase):
    async def test_a_transient_authorization_race_is_retried(self):
        database = _FencedDatabase()
        goals = _goals(database)
        calls = []

        async def tick_in(db, session_id):
            calls.append(session_id)
            if len(calls) < 3:
                raise _GoalAuthorizationRace(PermissionError("admission raced a writer"))

        goals._tick_in = tick_in
        await goals.tick("session")
        self.assertEqual(calls, ["session"] * 3)
        self.assertEqual(database.blocked, [])

    async def test_a_persistent_authorization_failure_blocks_once(self):
        database = _FencedDatabase()
        goals = _goals(database)

        async def tick_in(db, session_id):
            raise _GoalAuthorizationRace(PermissionError("admission refused"))

        goals._tick_in = tick_in
        await goals.tick("session")
        self.assertEqual(len(database.blocked), 1)
        status, reason = database.blocked[0]
        self.assertEqual(status, "blocked")
        self.assertIn("Requester or account access changed", reason)

    async def test_unavailable_source_model_route_blocks_once(self):
        database = _FencedDatabase()
        goals = _goals(database)

        async def tick_in(db, session_id):
            raise HTTPException(409, "The generated task's source model route is unavailable.")

        goals._tick_in = tick_in
        await goals.tick("session")
        self.assertEqual(len(database.blocked), 1)
        status, reason = database.blocked[0]
        self.assertEqual(status, "blocked")
        self.assertIn("source model route is unavailable", reason)

    async def test_other_http_failures_still_reach_the_callers(self):
        database = _FencedDatabase()
        goals = _goals(database)

        async def tick_in(db, session_id):
            raise HTTPException(503, "database is restarting")

        goals._tick_in = tick_in
        with self.assertRaises(HTTPException):
            await goals.tick("session")
        self.assertEqual(database.blocked, [])
