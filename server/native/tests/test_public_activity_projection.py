"""Public activity belongs to a single authorized conversation turn."""

import secrets
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from taskonaut.api import COOKIE, create_app
from taskonaut.models import Base, Session, Turn, User
from taskonaut.presentation import saved_activity
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

RUN = "turn-1"
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
RETIRED_PRIVATE_TOOLS = ("read_memory", "search_memory", "write_memory", "delete_memory")


def call(tool_name: str, arguments: dict[str, str], call_id: str) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart(tool_name, arguments, tool_call_id=call_id)],
        run_id=RUN,
        timestamp=T0,
    )


def result(tool_name: str, content: str, call_id: str) -> ModelRequest:
    return ModelRequest(
        parts=[ToolReturnPart(tool_name, content, tool_call_id=call_id)],
        run_id=RUN,
        timestamp=T0,
    )


class SavedActivityPrivacyTests(unittest.TestCase):
    def test_retired_memory_tools_keep_identity_and_hide_payloads(self):
        messages = []
        for index, name in enumerate(RETIRED_PRIVATE_TOOLS):
            call_id = f"memory-{index}"
            messages.append(call(name, {"query": f"synthetic note {name}"}, call_id))
            messages.append(result(name, f"synthetic note body {name}", call_id))
        messages.append(call("read_file", {"path": "notes.txt"}, "public-call"))
        messages.append(result("read_file", "public file body", "public-call"))

        activity = saved_activity(messages, RUN)

        self.assertEqual(len(activity), 2 * len(RETIRED_PRIVATE_TOOLS) + 2)
        for index, name in enumerate(RETIRED_PRIVATE_TOOLS):
            tool_call, tool_result = activity[2 * index], activity[2 * index + 1]
            self.assertEqual((tool_call["type"], tool_call["name"]), ("tool_call", name))
            self.assertEqual((tool_result["type"], tool_result["name"]), ("tool_result", name))
            self.assertIsNone(tool_call["arguments"])
            self.assertIsNone(tool_result["content"])

        public_call, public_result = activity[-2], activity[-1]
        self.assertEqual(public_call["arguments"], {"path": "notes.txt"})
        self.assertEqual(public_result["content"], "public file body")
        self.assertNotIn("synthetic note", repr(activity))


class SessionActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = Settings.model_validate({
            "_env_file": None, "data_dir": Path(directory.name), "database_url": "", "public_url": "http://localhost",
            "encryption_key": secrets.token_urlsafe(48), "gateway_url": "", "default_model": "", "model_routes": [],
        })
        settings.provision_models(())
        self.runtime = Runtime(settings)
        self.addAsyncCleanup(self.runtime.close)
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            owner, other = (User(username=name, display_name=name, password="unused", role="member")
                            for name in ("owner", "other"))
            db.add_all([owner, other])
            await db.flush()
            db.add(Session(id="chat", owner_id=owner.id, visibility="private", title="Chat", model=""))
            await db.flush()
            self.owner, self.other = owner.id, other.id
        app = create_app(self.runtime, run_dispatcher=False)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url)
        self.addAsyncCleanup(self.client.aclose)
        self.path = "/api/sessions/chat"

    def sign_in(self, actor):
        cookie, _ = self.runtime.security.issue_session(actor, 1)
        self.client.cookies.set(COOKIE, cookie)

    async def add_queue(self):
        async with self.runtime.database.sessions.begin() as db:
            chat = await db.get(Session, "chat")
            assert chat is not None
            chat.active_turn = RUN
            for index, status in enumerate(("waiting", "queued")):
                db.add(Turn(
                    id=RUN if index == 0 else "turn-2", session_id="chat", actor_id=self.owner,
                    request_key=status, request_fingerprint=status, workflow_id=status, prompt="",
                    model=f"model-{index}", status=status, created_at=T0.replace(second=index).isoformat(),
                ))

    async def test_embedded_and_separate_activity_select_the_same_turn_ahead_of_the_queue(self):
        self.sign_in(self.owner)
        response = await self.client.get(self.path + "/activity")
        self.assertEqual(response.json(), {"session_id": "chat", "turn": None, "events": []})
        await self.add_queue()
        saved = SimpleNamespace(messages=[call("read_file", {"path": "one"}, "same"), result("read_file", "one", "same")])
        with patch("taskonaut.progress.latest_turn_snapshot", return_value=saved) as read:
            response = await self.client.get(self.path + "/activity")
            self.assertEqual(response.headers["cache-control"], "no-store")
            journal = response.json()
            self.assertEqual(journal["turn"], {"id": RUN, "model": "model-0", "status": "waiting", "usage": {}})
            self.assertEqual(journal["events"][-1]["content"], "one")
            embedded = await self.client.get(self.path)
            self.assertEqual(embedded.json()["activity"], journal)
            self.assertIsNone((await self.client.get(self.path + "?include_activity=false")).json()["activity"])
            self.assertEqual([args.args[1] for args in read.await_args_list], [RUN, RUN])

    async def test_session_and_reader_are_checked_before_and_after_the_snapshot(self):
        self.assertEqual((await self.client.get(self.path + "/activity")).status_code, 401)
        self.sign_in(self.other)
        self.assertEqual((await self.client.get(self.path + "/activity")).status_code, 404)
        self.sign_in(self.owner)
        await self.add_queue()

        async def revoke(*_):
            async with self.runtime.database.sessions.begin() as db:
                chat = await db.get(Session, "chat")
                assert chat is not None
                chat.owner_id = self.other
            return SimpleNamespace(messages=[result("read_file", "no longer visible", "same")])

        with patch("taskonaut.progress.latest_turn_snapshot", side_effect=revoke):
            denied = await self.client.get(self.path + "/activity")
        self.assertEqual(denied.status_code, 404)
        self.assertNotIn("no longer visible", denied.text)


if __name__ == "__main__":
    unittest.main()
