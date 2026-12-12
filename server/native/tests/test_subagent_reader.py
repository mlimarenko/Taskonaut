"""Bounded, versioned reads of a completed subagent's public response and steps."""

import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai_harness.step_persistence import EventKind, RunRecord, StepEvent

from taskonaut import workspace
from taskonaut.runtime import Runtime

RUN = "run-subagent"
SESSION = "session-one"
TURN = "turn-one"
SECRET = "synthetic-gateway-secret"
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def response(run_id: str, *texts: str, phase: str | None = None) -> ModelResponse:
    return ModelResponse(parts=[
        TextPart(content=text, provider_details=None if phase is None else {"phase": phase})
        for text in texts
    ], run_id=run_id)


def event(index: int, kind: EventKind = "model_request_completed", tool: str | None = None, **extra) -> StepEvent:
    return StepEvent(
        run_id=RUN, kind=kind, step_index=index, timestamp=T0,
        tool_name=tool, error=extra.get("error"), metadata=extra.get("metadata", {}),
    )


class SessionContext:
    def __init__(self, database):
        self.database = database

    async def __aenter__(self):
        return self.database

    async def __aexit__(self, *_exc):
        return False


class FakeDatabase:
    def __init__(self, session_id=SESSION, turn_id=TURN, auth_version="authority-one"):
        self.session_id = session_id
        self.turn_id = turn_id
        self.auth_version = auth_version
        self.role = "member"
        self.session_calls = 0
        self.revoke_on = 0

    async def session(self, user, session_id, metadata_only=False):
        self.session_calls += 1
        if self.revoke_on and self.session_calls >= self.revoke_on:
            raise HTTPException(404, "Conversation not found.")
        if session_id != self.session_id:
            raise HTTPException(404, "Conversation not found.")
        if user.auth_version != self.auth_version:
            raise HTTPException(401, "Your session expired.")

    async def user(self, user_id):
        return SimpleNamespace(id=user_id, auth_version=self.auth_version, role=self.role)

    def sessions(self):
        return SessionContext(self)

    async def get(self, _model, identifier):
        return SimpleNamespace(id=self.turn_id, session_id=self.session_id, preparation=None, status="running") \
            if identifier == self.turn_id else None


class FakeSteps:
    def __init__(self, record, holder, events):
        self.record = record
        self.holder = holder
        self.events = events

    async def get_run(self, *, run_id):
        return self.record if run_id == self.record.run_id else None

    async def latest_snapshot(self, *, run_id, include_interrupted):
        return self.holder["snapshot"]

    async def list_events(self, *, run_id):
        return self.events


class SubagentReaderTests(unittest.IsolatedAsyncioTestCase):
    def make(self, messages=None, events=None, *, parent=TURN):
        self.user = SimpleNamespace(id="user-one", auth_version="authority-one", role="member")
        self.database = FakeDatabase()
        self.holder: dict[str, SimpleNamespace | None] = {"snapshot": SimpleNamespace(messages=list(messages or []))}
        record = RunRecord(run_id=RUN, parent_run_id=parent, started_at=T0)
        self.events = list(events) if events is not None else [event(index) for index in range(64)]
        self.steps = FakeSteps(record, self.holder, self.events)
        runtime = SimpleNamespace(
            database=self.database, stores=SimpleNamespace(steps=self.steps),
            settings=SimpleNamespace(gateway_key=SimpleNamespace(get_secret_value=lambda: SECRET)),
        )
        app = FastAPI()
        app.include_router(workspace.routes(cast(Runtime, runtime), lambda: self.user))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        labels = AsyncMock(return_value={RUN: SimpleNamespace(name="Cicero", avatar=0)})
        patcher = patch.object(workspace, "agent_labels", labels)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self.client.aclose)
        self.detail_url = f"/api/sessions/{SESSION}/subagents/{RUN}"

    async def detail(self):
        reply = await self.client.get(self.detail_url)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    async def part(self, revision, part=2, **params):
        return await self.client.get(self.detail_url, params={"revision": revision, "part": part, **params})

    async def test_detail_starts_at_the_beginning_and_exposes_both_pagers(self):
        fragments = [f"fragment-{index}-" + (chr(0x430 + index) * 9_000) for index in range(4)]
        self.make([response(RUN, *fragments)])
        body = await self.detail()
        self.assertTrue(body["output"].startswith("fragment-0-"))
        self.assertEqual(body["output_paging"]["parts"], 2)
        self.assertEqual(len(body["output"]), workspace.SUBAGENT_OUTPUT_CHARS)
        self.assertEqual(body["steps_paging"], {"total": 64, "offset": 0, "limit": 50})
        self.assertEqual([step["ordinal"] for step in body["steps"]], list(range(1, 51)))
        self.assertEqual(body["steps"][0]["kind"], "model_request_completed")
        first = await self.part(body["output_paging"]["revision"], 1)
        second = await self.part(body["output_paging"]["revision"], 2)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()["output"] + second.json()["output"], "\n\n".join(fragments))
        self.assertTrue(second.json()["output"].endswith("г" * 100))

    async def test_redaction_runs_before_splitting_and_unicode_reassembles(self):
        left = "a" * (workspace.SUBAGENT_OUTPUT_CHARS - 5)
        text = left + SECRET + "😀" + "б" * 400
        self.make([response(RUN, text)])
        body = await self.detail()
        revision = body["output_paging"]["revision"]
        parts = [(await self.part(revision, index)).json()["output"] for index in (1, 2)]
        self.assertNotIn(SECRET, parts[0] + parts[1])
        self.assertEqual("".join(parts), left + "[redacted]" + "😀" + "б" * 400)
        again = await self.detail()
        self.assertEqual(again["output_paging"]["revision"], revision)

    async def test_a_stale_revision_is_refused_without_the_previous_text(self):
        self.make([response(RUN, "x" * 30_000 + "TAIL-MARK")])
        body = await self.detail()
        revision = body["output_paging"]["revision"]
        self.holder["snapshot"] = SimpleNamespace(messages=[response(RUN, "x" * 30_000 + "TAIL-EDIT")])
        changed = await self.part(revision, 2)
        self.assertEqual(changed.status_code, 409)
        self.assertNotIn("TAIL-MARK", changed.text)
        self.assertNotIn("TAIL-EDIT", changed.text)
        self.assertNotIn("x" * 50, changed.text)
        fresh = await self.detail()
        self.assertNotEqual(fresh["output_paging"]["revision"], revision)

    async def test_a_normal_snapshot_change_keeps_the_public_revision(self):
        self.make([response(RUN, "a" * 30_000 + "TAIL")])
        body = await self.detail()
        revision = body["output_paging"]["revision"]
        snapshot = self.holder["snapshot"]
        assert snapshot is not None
        snapshot.messages.extend([
            response(RUN, "private reasoning", phase="reasoning"),
            response("another-run", "foreign text"),
        ])
        same = await self.part(revision, 2)
        self.assertEqual(same.status_code, 200, same.text)
        self.assertEqual(same.json()["output"], "TAIL")
        snapshot.messages.append(response(RUN, "public tail"))
        blocked = await self.part(revision, 2)
        self.assertEqual(blocked.status_code, 409)

    async def test_access_is_rechecked_before_the_part_answers(self):
        self.make([response(RUN, "a" * 30_000 + "TAIL")])
        body = await self.detail()
        revision = body["output_paging"]["revision"]
        self.database.revoke_on = self.database.session_calls + 2
        denied = await self.part(revision, 2)
        self.assertEqual(denied.status_code, 404)
        self.assertNotIn("TAIL", denied.text)

    async def test_a_run_outside_the_session_is_not_found(self):
        self.make([response(RUN, "a" * 30_000 + "TAIL")], parent="turn-other")
        reply = await self.client.get(self.detail_url)
        self.assertEqual(reply.status_code, 404)
        self.assertNotIn("TAIL", reply.text)

    async def test_step_pages_keep_the_global_ordinal(self):
        self.make([response(RUN, "a" * 30_000 + "LAST")])
        body = await self.detail()
        self.assertEqual(body["status"], "running")
        self.events[-1] = event(63, "run_completed")
        self.assertEqual((await self.detail())["status"], "completed")
        page = await self.part(body["output_paging"]["revision"], step_offset=50)
        self.assertEqual(page.status_code, 200, page.text)
        value = page.json()
        self.assertEqual(value["session_id"], SESSION)
        self.assertEqual(value["output"], "LAST")
        self.assertEqual(value["output_paging"]["part"], 2)
        self.assertEqual(value["steps_paging"], {"total": 64, "offset": 50, "limit": 50})
        self.assertEqual([step["ordinal"] for step in value["steps"]], list(range(51, 65)))
        for params in ({"step_offset": -1}, {"step_offset": 64}, {"part": 2}):
            rejected = await self.client.get(self.detail_url, params=params)
            self.assertEqual(rejected.status_code, 422)

    async def test_only_this_run_and_public_phases_become_readable(self):
        self.make([
            response(RUN, "PUBLIC"),
            response(RUN, "PRIVATE", phase="reasoning"),
            response("another-run", "FOREIGN"),
        ], [event(0, "tool_call_completed", "write_file", error="INTERNAL-ERROR",
                  metadata={"secret": "INTERNAL-META"}), event(1, "tool_call_started", "read_memory")])
        body = await self.detail()
        self.assertEqual(body["output"], "PUBLIC")
        self.assertNotIn("PRIVATE", json.dumps(body))
        self.assertNotIn("FOREIGN", json.dumps(body))
        self.assertEqual(set(body["steps"][0]), {"ordinal", "kind", "tool", "timestamp"})
        self.assertNotIn("INTERNAL", json.dumps(body))
        self.assertIsNone(body["steps"][1]["tool"])

    async def test_a_replaced_grant_is_refused(self):
        self.make([response(RUN, "short")])
        await self.detail()
        self.database.auth_version = "authority-two"
        reply = await self.client.get(self.detail_url)
        self.assertEqual(reply.status_code, 401)
        self.database.auth_version = self.user.auth_version
        self.database.role = "admin"
        self.assertEqual((await self.client.get(self.detail_url, params={"step_offset": 50})).status_code, 401)

    async def test_revision_belongs_to_the_current_reader_and_grant(self):
        self.make([response(RUN, "a" * 30_000 + "LAST")])
        revision = (await self.detail())["output_paging"]["revision"]
        self.user.id = "user-two"
        self.assertEqual((await self.part(revision)).status_code, 409)
        self.user.id = "user-one"
        self.database.auth_version = self.user.auth_version = "authority-two"
        self.assertEqual((await self.part(revision)).status_code, 409)

    async def test_empty_snapshot_and_events(self):
        self.make(events=[])
        self.holder["snapshot"] = None
        body = await self.detail()
        self.assertEqual(body["output"], "")
        self.assertIsNone(body["output_paging"])
        self.assertEqual(body["steps"], [])
        self.assertEqual(body["steps_paging"]["total"], 0)

    async def test_exactly_sized_public_text_has_no_pager(self):
        self.make([response(RUN, "z" * workspace.SUBAGENT_OUTPUT_CHARS)])
        body = await self.detail()
        self.assertIsNone(body["output_paging"])
        reply = await self.part("0" * 64, 2)
        self.assertEqual(reply.status_code, 409)
        short = await self.detail()
        self.assertEqual(short["output"], "z" * workspace.SUBAGENT_OUTPUT_CHARS)

    async def test_invalid_run_ids_and_parts_are_rejected(self):
        self.make([response(RUN, "a" * 30_000 + "TAIL")])
        body = await self.detail()
        revision = body["output_paging"]["revision"]
        for part in (0, 3, 10**12):
            reply = await self.part(revision, part)
            self.assertEqual(reply.status_code, 422)
            self.assertNotIn("TAIL", reply.text)
        reply = await self.part("not-a-revision", 2)
        self.assertEqual(reply.status_code, 422)
        reply = await self.client.get(f"/api/sessions/{SESSION}/subagents/bad%20id")
        self.assertEqual(reply.status_code, 404)
