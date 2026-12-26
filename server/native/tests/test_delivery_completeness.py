"""Delivery completeness separates creation, retention, download and external delivery."""

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.step_persistence import StepEvent

from taskonaut import delivery_report
from taskonaut.artifacts import retained_artifact
from taskonaut.database import Database
from taskonaut.delivery_report import delivery_report as build_report
from taskonaut.failure_diagnostics import FAILURE_KIND
from taskonaut.models import Artifact, Base, Delivery, Event, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore

T0 = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)


def started(call_id: str, name: str) -> StepEvent:
    return StepEvent(run_id="turn-1", kind="tool_call_started", step_index=1,
                     tool_call_id=call_id, tool_name=name, timestamp=T0)


def completed(call_id: str, name: str) -> StepEvent:
    return StepEvent(run_id="turn-1", kind="tool_call_completed", step_index=1,
                     tool_call_id=call_id, tool_name=name, timestamp=T0)


def failed(call_id: str, name: str) -> StepEvent:
    return StepEvent(run_id="turn-1", kind="tool_call_failed", step_index=1,
                     tool_call_id=call_id, tool_name=name, timestamp=T0)


def saved_snapshot(call_id: str, *parts) -> SimpleNamespace:
    call = ToolCallPart("save_artifact", {"path": "report.zip"}, tool_call_id=call_id)
    return SimpleNamespace(messages=[ModelResponse(parts=[call], run_id="turn-1"),
                                     ModelRequest(parts=list(parts))])


def stages(deliverable) -> dict:
    return {item.name: item for item in deliverable.stages}


class DeliveryReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="delivery-report-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        security = Security(Fernet.generate_key())
        self.database = Database(settings, security)
        self.addAsyncCleanup(self.database.engine.dispose)
        self.objects = ObjectStore(settings, security)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.owner = User(id="owner", username="owner", display_name="Owner", password="unused")
        self.content = b"archive\x00bytes"
        self.digest = await self.objects.put(self.content)
        async with self.database.sessions.begin() as db:
            db.add(self.owner)
            await db.flush()
            db.add(Session(id="session", owner_id="owner", model="test", visibility="private"))
            await db.flush()
            db.add(Turn(id="turn-1", session_id="session", actor_id="owner", model="test",
                        request_key="request", request_fingerprint="request", prompt="test",
                        workflow_id="turn-1", status="completed"))
        self.snapshots = {}
        self.events = []
        self.runtime = SimpleNamespace(
            database=self.database, objects=self.objects, security=security,
            stores=SimpleNamespace(steps=SimpleNamespace(latest_snapshot=self.snapshot)),
        )

    async def snapshot(self, *, run_id, include_interrupted):
        return self.snapshots.get(run_id)

    async def report(self):
        async def events(_runtime, _turn_id):
            return self.events

        async def attempts(*_args):
            return []
        with patch.object(delivery_report, "turn_events", events), \
                patch.object(delivery_report, "failed_attempts", attempts):
            return await build_report(self.runtime, self.owner, "session")

    async def add_artifact(self, *, content=None, content_hash=None, artifact_id="artifact",
                           name="report.zip", turn_status="completed"):
        async with self.database.sessions.begin() as db:
            db.add(retained_artifact(
                artifact_id=artifact_id, session_id="session", turn_id="turn-1", name=name,
                digest=self.digest, content=self.content if content is None else content,
            ))
            if content_hash is not None:
                (await db.get(Artifact, artifact_id)).content_hash = content_hash
            (await db.get(Turn, "turn-1")).status = turn_status

    async def test_created_deliverable_is_bound_to_its_step_and_verified_revision(self):
        await self.add_artifact()
        self.events = [started("call-1", "save_artifact"), completed("call-1", "save_artifact")]
        self.snapshots["turn-1"] = saved_snapshot("call-1", ToolReturnPart(
            "save_artifact", {"id": "artifact", "name": "report.zip", "bytes": len(self.content),
                              "sha256": hashlib.sha256(self.content).hexdigest()},
            tool_call_id="call-1",
        ))
        report = await self.report()
        item = report.deliverables[0]
        self.assertEqual((item.step.tool_call_id, item.requested_path), ("call-1", "report.zip"))
        self.assertEqual(item.source, "save_artifact")
        self.assertEqual(item.content_revision, hashlib.sha256(self.content).hexdigest())
        seen = stages(item)
        self.assertEqual((seen["creation"].state, seen["creation"].code), ("complete", "step_recorded"))
        self.assertEqual((seen["retention"].state, seen["retention"].code), ("complete", "digest_verified"))
        self.assertEqual((seen["download"].state, seen["download"].next_action), ("complete", "download"))
        self.assertEqual((seen["external_delivery"].state, seen["external_delivery"].code),
                         ("unavailable", "not_connected"))
        self.assertEqual(item.download_url, "/api/files/artifact")
        self.assertEqual(report.missing, [])

    async def test_missing_and_corrupt_objects_are_not_reported_as_available(self):
        await self.add_artifact()
        path = self.objects.directory / self.digest[:2] / self.digest
        path.unlink()
        item = (await self.report()).deliverables[0]
        seen = stages(item)
        self.assertEqual((seen["retention"].state, seen["retention"].code), ("failed", "object_missing"))
        self.assertEqual((seen["download"].state, seen["download"].code), ("failed", "source_unavailable"))
        path.write_bytes(b"corrupt")
        item = (await self.report()).deliverables[0]
        seen = stages(item)
        self.assertEqual((seen["retention"].state, seen["retention"].code), ("failed", "object_corrupt"))
        self.assertEqual(stages(item)["download"].state, "failed")

    async def test_recorded_revision_must_match_retained_bytes(self):
        await self.add_artifact(content_hash="0" * 64)
        item = (await self.report()).deliverables[0]
        self.assertEqual(stages(item)["retention"].code, "content_revision_mismatch")
        self.assertNotEqual(stages(item)["download"].state, "complete")

    async def test_failed_save_keeps_the_requested_output_visible_with_safe_diagnosis(self):
        async with self.database.sessions.begin() as db:
            db.add(Event(session_id="session", turn_id="turn-1", kind=FAILURE_KIND,
                         identity="failure", content=self.database.security.seal(json.dumps({
                             "exception_chain": [{"type": "WorkspaceUnavailableError"}],
                         }))))
        self.events = [started("call-1", "save_artifact"), failed("call-1", "save_artifact")]
        self.snapshots["turn-1"] = saved_snapshot("call-1", ToolReturnPart(
            outcome="retried", content="The workspace is no longer available.", tool_name="save_artifact", tool_call_id="call-1",
        ))
        report = await self.report()
        self.assertEqual(report.deliverables, [])
        item = report.missing[0]
        self.assertEqual((item.name, item.code, item.next_action),
                         ("report.zip", "creation_failed", "request_artifact"))
        self.assertEqual(item.failure.exception_chain[0].type, "WorkspaceUnavailableError")

    async def test_external_delivery_reports_the_recorded_channel_outcome(self):
        await self.add_artifact()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).surface = "slack"
            db.add(Delivery(id="delivery", identity="product-slack:turn-1:completed:artifact:artifact",
                            session_id="session", turn_id="turn-1", destination="{}", content="{}",
                            status="rejected"))
        item = (await self.report()).deliverables[0]
        seen = stages(item)
        self.assertEqual((seen["external_delivery"].state, seen["external_delivery"].code),
                         ("failed", "rejected"))
        self.assertEqual(seen["external_delivery"].next_action, "retry_external_delivery")
        async with self.database.sessions.begin() as db:
            (await db.get(Delivery, "delivery")).status = "sent"
        item = (await self.report()).deliverables[0]
        self.assertEqual(stages(item)["external_delivery"].state, "complete")


if __name__ == "__main__":
    unittest.main()
