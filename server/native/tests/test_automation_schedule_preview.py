"""Schedule preview matches Temporal's calendar, DST and admission semantics."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from app.automation_definitions import Timing
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio.client import ScheduleRange

from taskonaut.product_automation_definition import Definition as AutomationDefinition
from taskonaut.product_automation_models import ProductAutomationOccurrence
from taskonaut.product_automations import (
    ProductAutomationSchedule,
    ProductAutomationService,
    definition_digest,
    schedule_admission,
)


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def instants(timing: Timing, after: datetime, count: int = 4) -> list[str]:
    found, _ = timing.occurrences(after, count)
    return [item.at.astimezone(UTC).isoformat().replace("+00:00", "Z") for item in found]


class ScheduleOccurrenceTests(unittest.TestCase):
    def test_cron_fields_use_the_selected_zone(self):
        schedule = Timing(frequency="cron", cron="30 9 * * *", timezone="Europe/Berlin")
        found, gaps = schedule.occurrences(utc("2026-01-01T00:00:00Z"), 2)
        self.assertEqual([item.at.isoformat() for item in found],
                         ["2026-01-01T08:30:00+00:00", "2026-01-02T08:30:00+00:00"])
        self.assertEqual(found[0].local.isoformat(), "2026-01-01T09:30:00+01:00")
        self.assertEqual(found[0].offset_seconds, 3600)
        self.assertEqual(gaps, [])

    def test_spring_forward_skips_the_missing_wall_time(self):
        # 2026-03-08 02:30 does not exist in Los Angeles.
        schedule = Timing(frequency="cron", cron="30 2 * * *", timezone="America/Los_Angeles")
        found, gaps = schedule.occurrences(utc("2026-03-07T00:00:00Z"), 3)
        self.assertEqual([item.at.isoformat() for item in found], [
            "2026-03-07T10:30:00+00:00", "2026-03-09T09:30:00+00:00", "2026-03-10T09:30:00+00:00",
        ])
        self.assertEqual([item.local.isoformat() for item in gaps], ["2026-03-08T02:30:00"])
        self.assertEqual(gaps[0].reason, "dst_gap")

    def test_fall_back_fires_twice_for_the_repeated_hour(self):
        # 2026-11-01 01:30 occurs once in PDT and once in PST.
        schedule = Timing(frequency="cron", cron="30 1 * * *", timezone="America/Los_Angeles")
        found, gaps = schedule.occurrences(utc("2026-10-31T00:00:00Z"), 4)
        self.assertEqual([item.at.isoformat() for item in found], [
            "2026-10-31T08:30:00+00:00",
            "2026-11-01T08:30:00+00:00", "2026-11-01T09:30:00+00:00",
            "2026-11-02T09:30:00+00:00",
        ])
        self.assertEqual([item.dst for item in found], ["normal", "fold_first", "fold_second", "normal"])
        self.assertEqual([item.offset_seconds for item in found[1:3]], [-25200, -28800])
        self.assertEqual(found[1].local.replace(tzinfo=None), found[2].local.replace(tzinfo=None))
        self.assertEqual(gaps, [])

    def test_repeated_hour_instants_stay_in_instant_order(self):
        schedule = Timing(frequency="cron", cron="*/30 * * * *", timezone="America/Los_Angeles")
        self.assertEqual(instants(schedule, utc("2026-11-01T07:30:00Z"), 5), [
            "2026-11-01T08:00:00Z", "2026-11-01T08:30:00Z",
            "2026-11-01T09:00:00Z", "2026-11-01T09:30:00Z",
            "2026-11-01T10:00:00Z",
        ])

    def test_one_time_is_the_saved_utc_instant(self):
        schedule = Timing(
            frequency="once", timezone="America/Los_Angeles",
            run_at=datetime(2026, 3, 8, 2, 30, tzinfo=ZoneInfo("America/Los_Angeles")),
        )
        found, gaps = schedule.occurrences(utc("2026-03-07T00:00:00Z"), 2)
        self.assertEqual(found[0].at.isoformat(), "2026-03-08T10:30:00+00:00")
        self.assertEqual(found[0].local.isoformat(), "2026-03-08T03:30:00-07:00")
        self.assertEqual(gaps, [])
        self.assertEqual(schedule.occurrences(utc("2026-03-09T00:00:00Z"), 2), ([], []))

    def test_day_of_month_and_weekday_must_both_match(self):
        # Temporal requires both fields, unlike classic cron's either/or rule.
        schedule = Timing(frequency="cron", cron="0 0 13 * 5", timezone="UTC")
        self.assertEqual(instants(schedule, utc("2026-01-01T00:00:00Z"), 3), [
            "2026-02-13T00:00:00Z", "2026-03-13T00:00:00Z", "2026-11-13T00:00:00Z",
        ])

    def test_sunday_may_be_written_as_seven(self):
        schedule = Timing(frequency="cron", cron="0 9 * * 7", timezone="UTC")
        found, _ = schedule.occurrences(utc("2026-01-01T00:00:00Z"), 1)
        self.assertEqual(found[0].local.weekday(), 6)  # Python Monday=0, so Sunday=6.

    def test_unreachable_calendar_ends_without_an_occurrence(self):
        schedule = Timing(frequency="cron", cron="0 0 30 2 *", timezone="UTC")
        self.assertEqual(schedule.occurrences(utc("2026-01-01T00:00:00Z"), 1), ([], []))

    def test_preview_limit_is_observed(self):
        schedule = Timing(frequency="hourly", time="09:00", timezone="UTC")
        found, _ = schedule.occurrences(utc("2026-01-01T00:00:00Z"), 3)
        self.assertEqual([item.at.minute for item in found], [0, 0, 0])
        self.assertEqual([item.at.hour for item in found], [1, 2, 3])

    def test_preview_reads_the_same_fields_as_the_temporal_spec(self):
        cron = Timing(frequency="cron", cron="30 2 * * *", timezone="America/Los_Angeles")
        self.assertEqual(cron.spec().cron_expressions, ["30 2 * * *"])
        weekly = Timing(frequency="weekly", weekday=3, time="09:30", timezone="Europe/Berlin")
        calendar = weekly.spec().calendars[0]
        self.assertEqual(calendar.hour, [ScheduleRange(9)])
        self.assertEqual(calendar.minute, [ScheduleRange(30)])
        self.assertEqual(calendar.day_of_week, [ScheduleRange(3)])
        self.assertEqual(weekly.spec().time_zone_name, "Europe/Berlin")


class ScheduleAdmissionTests(unittest.TestCase):
    def test_disabled_schedule_fences_new_and_queued_occurrences(self):
        self.assertEqual(schedule_admission("disabled", "ready", False, "current"),
                         ("fenced_disabled", "disabled_by_owner"))

    def test_retired_schedule_stays_fenced(self):
        self.assertEqual(schedule_admission("retired", "ready", False, "current"), ("fenced_retired", "retired"))

    def test_stale_sync_fences_until_the_scheduler_confirms(self):
        self.assertEqual(schedule_admission("enabled", "ready", True, "current"),
                         ("fenced_stale", "scheduler_sync_pending"))
        self.assertEqual(schedule_admission("enabled", "pending", False, "current"),
                         ("fenced_stale", "scheduler_sync_pending"))

    def test_revoked_authority_is_not_restored_by_resuming(self):
        self.assertEqual(schedule_admission("enabled", "ready", False, "revoked"),
                         ("fenced_blocked", "authority_revoked"))

    def test_ready_schedule_accepts_occurrences(self):
        self.assertEqual(schedule_admission("enabled", "ready", False, "current"), ("accept", "accept"))
        self.assertEqual(schedule_admission("not_migrated", "not_migrated", False, "not_migrated"),
                         ("not_migrated", "native_binding_missing"))


class SchedulePreviewAssemblyTests(unittest.IsolatedAsyncioTestCase):
    """The preview reads the saved binding, the receipts and (when needed) Temporal."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(ProductAutomationOccurrence.__table__.create)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    @staticmethod
    def definition() -> AutomationDefinition:
        return AutomationDefinition(name="Digest", prompt="Summarize the inbox.", triggers=[{
            "id": "t1", "schedule": {"frequency": "cron", "cron": "0 9 * * *", "timezone": "Europe/Berlin"},
        }])

    async def view(self, *, state: str = "paused", sync_state: str = "ready", revision: int = 1,
                   revoked: bool = False, occurrence: ProductAutomationOccurrence | None = None) -> dict:
        definition = self.definition()
        binding = SimpleNamespace(
            state=state, sync_state=sync_state, source_revision=revision,
            definition_digest=definition_digest(definition), synced_generation=1, generation=1,
            owner_id="owner", authority_version="a" * 64, schedule_ids="[]",
        )
        row = {"id": "a" * 32, "owner_id": "owner", "revision": 1, "paused": 1}

        async def require_current(_grant):
            if revoked:
                raise HTTPException(401, "Product authority changed.")
            return SimpleNamespace(id="owner")

        async def connect():
            raise OSError("Temporal is offline")

        service = object.__new__(ProductAutomationService)
        service.identity = SimpleNamespace(require_current=require_current)
        service.connect = connect
        if occurrence is not None:
            async with self.sessions.begin() as db:
                db.add(occurrence)
        async with self.sessions() as db:
            result = await service._schedule_view(
                db, row, definition, binding, SimpleNamespace(id="owner"), limit=3,
            )
        assert result is not None
        ProductAutomationSchedule.model_validate(result)
        return result

    async def test_paused_schedule_has_no_next_fire_and_still_previews(self):
        result = await self.view()
        self.assertEqual(result["desired"], "disabled")
        self.assertEqual(result["admission"], "fenced_disabled")
        self.assertEqual(result["admission_reason"], "disabled_by_owner")
        self.assertIsNone(result["next_fire"])
        self.assertEqual(result["next_fire_source"], "none")
        self.assertGreater(len(result["occurrences"]), 0)
        self.assertEqual(result["catchup_seconds"], 900)
        self.assertEqual(result["jitter_seconds"], 0)
        self.assertEqual(result["overlap"], "allow_all")

    async def test_revoked_authority_blocks_admission(self):
        result = await self.view(state="active", revoked=True)
        self.assertEqual(result["authority"], "revoked")
        self.assertEqual(result["admission"], "fenced_blocked")
        self.assertEqual(result["admission_reason"], "authority_revoked")

    async def test_stale_definition_fences_until_sync_confirms(self):
        result = await self.view(state="active", revision=2)
        self.assertTrue(result["stale"])
        self.assertEqual(result["admission"], "fenced_stale")
        self.assertEqual(result["admission_reason"], "scheduler_sync_pending")

    async def test_unavailable_scheduler_falls_back_to_computed_next_fire(self):
        result = await self.view(state="active")
        self.assertEqual(result["admission"], "accept")
        self.assertEqual(result["next_fire_source"], "computed")
        self.assertEqual(result["next_fire"], result["occurrences"][0]["utc"])

    async def test_last_receipt_reports_scheduled_and_admission_times(self):
        occurrence = ProductAutomationOccurrence(
            occurrence=f"native:{'a' * 32}:t1:2026-01-02T08:00:00+00:00", automation_id="a" * 32,
            generation=1, source_revision=1, trigger_id="t1", owner_id="owner",
            status="skipped", detail="Occurrence exceeded the fifteen-minute catch-up window.",
            created_at="2026-01-02T08:16:00+00:00",
        )
        result = await self.view(occurrence=occurrence)
        self.assertEqual(result["missed_reason"], "catchup_window")
        self.assertEqual(result["last_outcome"]["status"], "skipped")
        self.assertEqual(result["last_outcome"]["scheduled_at"], "2026-01-02T08:00:00Z")
        self.assertIsNone(result["last_outcome"]["admitted_at"])
        self.assertEqual(result["last_outcome"]["recorded_at"], "2026-01-02T08:16:00+00:00")

    async def test_last_receipt_projects_terminal_turn_status(self):
        from taskonaut.models import Turn
        from taskonaut.product_automation_models import ProductAutomationTurn

        async with self.engine.begin() as connection:
            await connection.run_sync(Turn.__table__.create)
            await connection.run_sync(ProductAutomationTurn.__table__.create)
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="turn-1", session_id="sess-1", actor_id="owner", model="deepseek-flash",
                status="completed", request_key="req-1", request_fingerprint="fp-1", prompt="sealed",
                workflow_id="wf-1",
            ))
        occurrence = ProductAutomationOccurrence(
            occurrence=f"native:{'a' * 32}:t1:2026-01-02T08:00:00+00:00", automation_id="a" * 32,
            generation=1, source_revision=1, trigger_id="t1", owner_id="owner",
            status="admitted", detail="Admitted to the native execution core.",
            session_id="sess-1", turn_id="turn-1", created_at="2026-01-02T08:00:01+00:00",
        )
        result = await self.view(occurrence=occurrence)
        self.assertEqual(result["last_outcome"]["outcome"], "admitted")
        self.assertEqual(result["last_outcome"]["status"], "completed")
        self.assertEqual(result["last_outcome"]["admitted_at"], "2026-01-02T08:00:01+00:00")


class AutomationPreviewPinTests(unittest.IsolatedAsyncioTestCase):
    """The automation preview projects its own saved exact pin, not a catalog."""

    async def test_preview_projects_the_saved_pinned_graph(self):
        from taskonaut.agent_graph_contracts import GraphPinnedEntry, GraphPinnedRevision, GraphReference
        from taskonaut.model_catalog import ModelSelection

        pin = GraphPinnedRevision(
            graph=GraphReference(id="hidden", revision=2), name="Hidden process",
            entry=GraphPinnedEntry(
                id="worker", label="Worker", kind="agent",
                selection=ModelSelection(model="test", effort=None),
            ),
            allow_entry_override=False,
        )
        definition = AutomationDefinition(
            name="Review", prompt="Review the change.",
            triggers=[{"id": "t1", "schedule": {"frequency": "daily", "time": "09:00"}}],
            graph=GraphReference(id="hidden", revision=2),
        )
        row = {
            "id": "a" * 32, "owner_id": "owner", "revision": 1, "paused": 0,
            "definition": definition.model_dump_json(),
        }

        class Session:
            async def __aenter__(self):
                return SimpleNamespace(get=AsyncMock(return_value=None))

            async def __aexit__(self, *_args):
                return False

        service = object.__new__(ProductAutomationService)
        service.database = SimpleNamespace(
            sessions=Session,
            graphs=SimpleNamespace(executable_pinned_revision=AsyncMock(return_value=pin)),
        )
        service.identity = SimpleNamespace(require_current=AsyncMock(return_value=SimpleNamespace(id="owner")))
        service._row = AsyncMock(return_value=row)
        service.blockers = AsyncMock(return_value=[])
        service._schedule_view = AsyncMock(return_value=None)

        result = await service.preview(SimpleNamespace(), "a" * 32)
        self.assertEqual(result["pinned_graph"]["graph"], {"id": "hidden", "revision": 2})
        self.assertEqual(result["pinned_graph"]["name"], "Hidden process")
        self.assertEqual(result["pinned_graph"]["entry"], {
            "id": "worker", "label": "Worker", "kind": "agent",
            "selection": {"model": "test", "effort": None},
        })


if __name__ == "__main__":
    unittest.main()
