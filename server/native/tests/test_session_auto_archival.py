"""Tests for hardened Database.archive_stale_sessions() behavior."""

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from taskonaut.database import Database
from taskonaut.goal_models import Goal
from taskonaut.models import Base, Effect, Event, Session, SessionPreference, Turn, User
from taskonaut.settings import Settings


class SessionAutoArchivalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp.name) / 'test.db'}")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.settings = Settings(
            database_url="sqlite+aiosqlite:///:memory:",
            encryption_key="a" * 44,
        )

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    def _db(self, settings: Settings | None = None) -> Database:
        database = object.__new__(Database)
        database.sessions = self.sessions
        database.settings = settings or self.settings
        return database

    async def test_preserves_pinned_paused_blocked_goals_and_pending_effects(self):
        ref = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
        old = (ref - timedelta(hours=300)).isoformat()
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            # Pinned session -> preserved
            db.add(Session(id="pinned-old", owner_id="u1", model="m1", surface="web", status="idle", updated_at=old))
            db.add(SessionPreference(user_id="u1", session_id="pinned-old", pinned=True))
            # Paused goal -> preserved
            db.add(Session(id="paused-goal", owner_id="u1", model="m1", surface="web", status="failed", updated_at=old))
            db.add(Goal(
                session_id="paused-goal", owner_id="u1", auth_version=1,
                objective="paused", status="paused", model="m1", grants_key="g",
            ))
            # Blocked goal -> preserved
            db.add(Session(id="blocked-goal", owner_id="u1", model="m1", surface="web", status="failed", updated_at=old))
            db.add(Goal(
                session_id="blocked-goal", owner_id="u1", auth_version=1,
                objective="blocked", status="blocked", model="m1", grants_key="g",
            ))
            # Pending effect -> preserved
            db.add(Session(id="pending-eff", owner_id="u1", model="m1", surface="web", status="failed", updated_at=old))
            db.add(Turn(
                id="t-eff", session_id="pending-eff", actor_id="u1", request_key="r-eff",
                request_fingerprint="a" * 64, prompt="p", model="m1", status="failed",
                workflow_id="wf-eff", created_at=old, finished_at=old,
            ))
            db.add(Effect(
                id="eff-1", session_id="pending-eff", turn_id="t-eff", actor_id="u1",
                tool_name="t", arguments="{}", fingerprint="b" * 64, state="pending",
            ))
            # Control stale session with terminal turn -> archived + audit Event emitted
            db.add(Session(id="stale-ok", owner_id="u1", model="m1", surface="web", status="failed", updated_at=old))
            db.add(Turn(
                id="t-ok", session_id="stale-ok", actor_id="u1", request_key="r-ok",
                request_fingerprint="c" * 64, prompt="p", model="m1", status="failed",
                workflow_id="wf-ok", created_at=old, finished_at=old,
            ))

        archived = await self._db().archive_stale_sessions(reference_time=ref)
        self.assertEqual(archived, 1)

        async with self.sessions() as db:
            self.assertTrue((await db.get(Session, "stale-ok")).archived)
            for sid in ("pinned-old", "paused-goal", "blocked-goal", "pending-eff"):
                self.assertFalse((await db.get(Session, sid)).archived, sid)
            events = list((await db.scalars(
                select(Event).where(Event.kind == "session_auto_archived")
            )).all())
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event.session_id, "stale-ok")
            self.assertEqual(event.turn_id, "t-ok")
            expected_cutoff = (ref - timedelta(hours=48)).isoformat()
            self.assertEqual(event.identity, f"session-auto-archived:stale-ok:{expected_cutoff}")
            payload = json.loads(event.content)
            self.assertEqual(payload["surface"], "web")
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["cutoff_hours"], 48)
            self.assertEqual(payload["archived_at"], ref.isoformat())

    async def test_slack_bucket_is_separate_from_web(self):
        ref = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
        iso = lambda hours: (ref - timedelta(hours=hours)).isoformat()  # noqa: E731
        settings = self.settings.model_copy(update={
            "session_auto_archive_slack_failed_hours": 10,
            "session_auto_archive_slack_idle_hours": 20,
            "session_auto_archive_web_failed_hours": 100,
            "session_auto_archive_web_idle_hours": 200,
        })
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            db.add(Session(id="slack-fail-old", owner_id="u1", model="m1", surface="slack", status="failed", updated_at=iso(12)))
            db.add(Session(id="slack-idle-old", owner_id="u1", model="m1", surface="slack", status="idle", updated_at=iso(25)))
            db.add(Session(id="web-fail-same", owner_id="u1", model="m1", surface="web", status="failed", updated_at=iso(12)))
            db.add(Session(id="web-idle-same", owner_id="u1", model="m1", surface="web", status="idle", updated_at=iso(25)))

        archived = await self._db(settings).archive_stale_sessions(reference_time=ref)
        self.assertEqual(archived, 2)

        async with self.sessions() as db:
            self.assertTrue((await db.get(Session, "slack-fail-old")).archived)
            self.assertTrue((await db.get(Session, "slack-idle-old")).archived)
            self.assertFalse((await db.get(Session, "web-fail-same")).archived)
            self.assertFalse((await db.get(Session, "web-idle-same")).archived)

    async def test_disabled_bucket_does_not_starve_enabled_bucket(self):
        ref = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
        very_old = (ref - timedelta(hours=5000)).isoformat()
        stale = (ref - timedelta(hours=100)).isoformat()
        settings = self.settings.model_copy(update={
            "session_auto_archive_automation_failed_hours": 0,
            "session_auto_archive_automation_idle_hours": 0,
            "session_auto_archive_web_failed_hours": 48,
            "session_auto_archive_web_idle_hours": 168,
        })
        async with self.sessions.begin() as db:
            db.add(User(id="u1", username="u1", display_name="U1", password="x", role="admin"))
            for idx in range(20):
                db.add(Session(
                    id=f"disabled-{idx}", owner_id="u1", model="m1",
                    surface="automation", status="failed", updated_at=very_old,
                ))
            db.add(Session(
                id="enabled-web", owner_id="u1", model="m1",
                surface="web", status="failed", updated_at=stale,
            ))

        archived = await self._db(settings).archive_stale_sessions(reference_time=ref, limit=2)
        self.assertEqual(archived, 1)

        async with self.sessions() as db:
            self.assertTrue((await db.get(Session, "enabled-web")).archived)
            for idx in range(20):
                self.assertFalse((await db.get(Session, f"disabled-{idx}")).archived)
