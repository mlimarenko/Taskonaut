"""Overlap policy admits, skips or bounds a real automation run lineage."""

import tempfile
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.client import ScheduleOverlapPolicy
from temporalio.exceptions import ApplicationError

from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_models import ProductAutomationBinding, ProductAutomationOccurrence
from taskonaut.product_automations import ProductAutomationService, definition_digest
from taskonaut.product_config import CORE_IDENTITY
from taskonaut.settings import Settings


def definition(overlap: str = "allow_all") -> Definition:
    return Definition.model_validate({
        "name": "Review cycle",
        "prompt": "Review the pending change.",
        "triggers": [{"id": "daily", "schedule": {"frequency": "daily", "time": "09:00"}}],
        "overlap": overlap,
        "harness": CORE_IDENTITY,
    })


class AutomationOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(
                "CREATE TABLE automation_runs (occurrence TEXT PRIMARY KEY, automation_id TEXT, "
                "outcome TEXT, created_at TEXT)"
            ))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        directory = tempfile.TemporaryDirectory(prefix="automation-overlap-")
        self.addCleanup(directory.cleanup)
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name), product_mode="standalone",
        )
        self.actor = User(
            id="owner", username="owner", display_name="Owner",
            password="unused", role="member", enabled=True, auth_version=1,
        )
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=settings,
            engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
            admit_automation=AsyncMock(),
        )
        self.service = ProductAutomationService(
            self.database, SimpleNamespace(schema="test"), SimpleNamespace(), AsyncMock(),
        )
        # The admission query uses the legacy receipt table; SQLite has no schema.
        self.service._table = lambda name: name
        self.service.identity = SimpleNamespace(
            authorize_admission=AsyncMock(return_value=self.actor),
        )
        self.identity = "a" * 32
        self.trigger = "daily"
        self.scheduled = datetime.now(UTC)
        self.occurrence = f"native:{self.identity}:{self.trigger}:{self.scheduled.isoformat()}"
        async with self.sessions.begin() as db:
            db.add(self.actor)
            db.add(Session(id="session", owner_id="owner", model="test", visibility="private"))
            await db.flush()
            db.add(Turn(
                id="active", session_id="session", actor_id="owner",
                request_key="active", request_fingerprint="f", prompt="fixture",
                model="test", status="running", workflow_id="workflow-active",
            ))
        self.service.identity.authorize_admission = AsyncMock(return_value=self.actor)

    async def seed_binding(self, value: Definition) -> None:
        async with self.sessions.begin() as db:
            db.add(ProductAutomationBinding(
                id=self.identity, owner_id="owner", authority_version="c" * 64,
                source_revision=1, generation=1, state="active", sync_state="ready",
                definition_digest=definition_digest(value), synced_generation=1,
            ))
            db.add(ProductAutomationOccurrence(
                occurrence="previous", automation_id=self.identity, generation=1,
                source_revision=1, trigger_id=self.trigger, owner_id="owner",
                session_id="session", turn_id="active", status="started",
            ))

    def patch_admission(self, value: Definition):
        row = {
            "id": self.identity, "owner_id": "owner", "revision": 1,
            "paused": True, "definition": value.model_dump_json(),
        }

        @contextmanager
        def admitted():
            with (
                patch.object(self.service, "_writer", AsyncMock()),
                patch.object(self.service, "_row", AsyncMock(return_value=row)),
                patch.object(self.service, "_old_active", AsyncMock(return_value=False)),
                patch.object(self.service, "_execution_context", AsyncMock(return_value=([], None))),
                patch.object(self.service, "_receipt", AsyncMock(side_effect=lambda *a, **_: {"status": a[5]})),
            ):
                yield

        return admitted()

    async def admit(self, value: Definition):
        with self.patch_admission(value):
            return await self.service.admit(
                self.identity, 1, 1, self.trigger, self.occurrence, self.scheduled.isoformat(),
            )

    async def test_skip_policy_records_the_occurrence_without_a_run(self):
        value = definition("skip")
        await self.seed_binding(value)
        result = await self.admit(value)
        self.assertEqual(result, {"status": "skipped"})
        self.database.admit_automation.assert_not_awaited()

    async def test_queue_policy_retries_inside_the_bounded_window(self):
        value = definition("queue")
        await self.seed_binding(value)
        with self.assertRaises(ApplicationError) as error:
            await self.admit(value)
        self.assertEqual(error.exception.message, "overlap_queue_waiting")
        self.database.admit_automation.assert_not_awaited()

    async def test_allow_all_admits_while_the_previous_run_is_active(self):
        value = definition("allow_all")
        await self.seed_binding(value)
        self.database.admit_automation = AsyncMock(return_value=(Session(), Turn()))
        with self.patch_admission(value):
            result = await self.service.admit(
                self.identity, 1, 1, self.trigger, self.occurrence, self.scheduled.isoformat(),
            )
        self.assertEqual(result, {"status": "admitted"})
        self.database.admit_automation.assert_awaited()

    def test_schedule_policy_maps_the_definition(self):
        self.assertEqual(self.service._schedule_overlap(definition("skip")), ScheduleOverlapPolicy.SKIP)
        self.assertEqual(self.service._schedule_overlap(definition("queue")), ScheduleOverlapPolicy.BUFFER_ONE)
        self.assertEqual(
            self.service._schedule_overlap(definition("allow_all")), ScheduleOverlapPolicy.ALLOW_ALL,
        )

    def test_old_definitions_default_to_allow_all(self):
        saved = definition("skip").model_dump(mode="json")
        saved.pop("overlap")
        self.assertEqual(Definition.model_validate(saved).overlap, "allow_all")

    def test_unknown_overlap_policy_is_rejected(self):
        with self.assertRaises(ValueError):
            definition("sometimes")
