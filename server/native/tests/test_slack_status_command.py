"""Slack status reads the task record the web UI reads, not its own transport."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import func, select

from taskonaut.database import Database
from taskonaut.delegation_models import DelegatedSession
from taskonaut.models import (
    STANDALONE_SLACK_INSTANCE,
    Delivery,
    Event,
    Message,
    Session,
    SlackInbox,
    SlackThread,
    Turn,
    User,
)
from taskonaut.product_slack import ProductSlack
from taskonaut.product_slack_models import ProductSlackBinding
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.slack import admit_one, stage_deliveries
from taskonaut.slack_commands import SlackCommand
from taskonaut.slack_control import control_turn
from taskonaut.slack_messages import session_url
from taskonaut.swarm_models import SwarmMember
from taskonaut.task_state import read, text

TEAM, CHANNEL, THREAD = "T00000001", "C00000001", "1700000000.000001"
PUBLIC_URL = "https://taskonaut.example"


class StatusControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(
            Settings.model_construct(database_url="sqlite+aiosqlite:///:memory:", default_model="test"), None,
        )
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            for model in (
                User, Session, Turn, SlackThread, SlackInbox, Delivery, Message, Event,
                DelegatedSession, SwarmMember, ProductSlackBinding,
            ):
                await connection.run_sync(model.__table__.create)
        self.security = Security(Fernet.generate_key())
        self.runtime = SimpleNamespace(
            database=self.database, security=self.security,
            settings=SimpleNamespace(
                default_model="test", public_url=PUBLIC_URL, slack_team_id=TEAM,
            ),
        )
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        slack_user_id="UALICE"))
            db.add(User(id="stranger", username="stranger", display_name="Stranger", password="unused",
                        slack_user_id="UBOB"))
            await db.flush()
            db.add(Session(
                id="session-1", owner_id="actor", title="Task", model="test", visibility="shared",
                surface="slack", status="waiting", active_turn="turn-1",
            ))
            db.add(Session(
                id="private-1", owner_id="actor", title="Private", model="test", visibility="private",
                surface="slack", status="running", active_turn="turn-private",
            ))
            await db.flush()
            db.add(Turn(
                id="turn-1", session_id="session-1", actor_id="actor", request_key="message-1",
                request_fingerprint="f" * 64, prompt=self.security.seal("Do the work."),
                model="test", status="waiting", workflow_id="conversation-1",
            ))
            db.add(Turn(
                id="turn-private", session_id="private-1", actor_id="actor", request_key="message-private",
                request_fingerprint="f" * 64, prompt=self.security.seal("Private work."),
                model="test", status="running", workflow_id="conversation-private",
            ))
        self.actor = await self.user("actor")
        self.stranger = await self.user("stranger")

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def user(self, identity):
        async with self.sessions() as db:
            return await db.get(User, identity)

    async def count(self, model):
        async with self.sessions() as db:
            return await db.scalar(select(func.count()).select_from(model))

    async def count_turns(self, session_id):
        async with self.sessions() as db:
            return await db.scalar(select(func.count()).select_from(Turn).where(
                Turn.session_id == session_id,
            ))

    def bind_standalone(self, session_id="session-1", thread_ts=THREAD):
        return SlackThread(
            id="thread-" + session_id, instance_id=STANDALONE_SLACK_INSTANCE, team_id=TEAM,
            channel_id=CHANNEL, thread_ts=thread_ts, session_id=session_id,
        )

    def inbox(self, identity, text_value="status", user_id="UALICE", ts=THREAD):
        payload = {
            "team_id": TEAM,
            "event": {
                "type": "app_mention", "text": text_value, "channel": CHANNEL, "ts": ts,
                "thread_ts": THREAD, "user": user_id, "event_id": "Ev" + identity,
            },
        }
        return SlackInbox(id=identity, payload=self.security.seal(json.dumps(payload)))

    async def test_task_status_is_the_web_record_and_survives_its_own_notice(self):
        state = await read(self.database, self.actor, "session-1")
        self.assertEqual((state.status, state.turn_status), ("waiting", "waiting"))
        self.assertEqual(text(state), "A task is waiting for your answer.")

        notice = await control_turn(self.runtime, self.actor, "session-1", "command:status-1", text(state))
        self.assertEqual(notice.status, "completed")
        # The saved status answer is the latest turn, but it is not the task.
        async with self.sessions.begin() as db:
            session = await db.get(Session, "session-1")
            self.assertEqual((session.status, session.active_turn), ("waiting", "turn-1"))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Message)), 1)
        again = await read(self.database, self.actor, "session-1")
        self.assertEqual(again, state)
        self.assertEqual(text(again), "A task is waiting for your answer.")

        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn-1")
            session = await db.get(Session, "session-1")
            turn.status = session.status = "running"
        running = await read(self.database, self.actor, "session-1")
        self.assertEqual(text(running), "A task is running in this conversation.")

        # answer_settlement leaves the session idle with no active turn. The
        # answer still names the completed work, not the earlier control reply.
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn-1")
            session = await db.get(Session, "session-1")
            turn.status, turn.finished_at = "completed", turn.created_at
            session.status, session.active_turn = "idle", None
        before = await self.count_turns("session-1")
        first = await read(self.database, self.actor, "session-1")
        second = await read(self.database, self.actor, "session-1")
        self.assertEqual(first, second)
        self.assertEqual(first.last_status, "completed")
        self.assertEqual(text(first), "The last task completed.")
        self.assertEqual(await self.count_turns("session-1"), before)

    async def test_empty_conversation_is_not_a_completed_task(self):
        async with self.sessions.begin() as db:
            db.add(Session(id="empty-1", owner_id="actor", title="Empty", model="test", visibility="shared"))
        state = await read(self.database, self.actor, "empty-1")
        self.assertIsNone(state.last_status)
        self.assertEqual(text(state), "No task has run in this conversation yet.")

    async def test_foreign_user_never_reads_a_private_task(self):
        with self.assertRaises(HTTPException) as caught:
            await read(self.database, self.stranger, "private-1")
        self.assertEqual(caught.exception.status_code, 404)

    async def test_product_status_forms_the_real_thread_delivery(self):
        thread = self.bind_standalone()
        binding = ProductSlackBinding(
            session_id="session-1", source_run_id=None, requester_id="actor", instance_id=STANDALONE_SLACK_INSTANCE,
            team_id=TEAM, channel_id=CHANNEL, thread_ts=THREAD, started_ts=THREAD, paused=True,
            connection_authority="authority",
        )
        async with self.sessions.begin() as db:
            db.add(thread)
            db.add(binding)
        slack = object.__new__(ProductSlack)
        slack.settings = SimpleNamespace(public_url=PUBLIC_URL)
        slack.runtime = self.runtime
        turns = await self.count(Turn)

        await slack.command(self.actor, thread, binding, "status", "status-1")

        self.assertEqual(await self.count(Turn), turns + 1)
        async with self.sessions() as db:
            delivery, = list(await db.scalars(select(Delivery)))
            destination = json.loads(delivery.destination)
            content = json.loads(self.security.unseal(delivery.content))
        self.assertEqual(destination["control"], True)
        self.assertEqual((destination["channel"], destination["thread_ts"]), (CHANNEL, THREAD))
        self.assertEqual(
            content, {"text": "A task is waiting for your answer.\n" + session_url(PUBLIC_URL, "session-1")},
        )
        self.assertNotIn("listening", content["text"])
        self.assertNotIn("paused", content["text"])

    async def test_standalone_status_answers_once_without_creating_a_task(self):
        inbox = self.inbox("inbox-1")
        async with self.sessions.begin() as db:
            db.add(self.bind_standalone())
            db.add(inbox)
        self.database.submit = AsyncMock()
        sessions, turns = await self.count(Session), await self.count(Turn)

        await admit_one(self.runtime, inbox)

        self.database.submit.assert_not_awaited()
        self.assertEqual((await self.count(Session), await self.count(Turn)), (sessions, turns + 1))
        await stage_deliveries(self.runtime)
        async with self.sessions() as db:
            inbox = await db.get(SlackInbox, "inbox-1")
            control = list(await db.scalars(select(Delivery).where(
                Delivery.identity.startswith("slack-control:"),
            )))
            control_turn = await db.scalar(select(Turn).where(
                Turn.workflow_id.startswith("taskonaut-slack-control-"),
            ))
            normal = list(await db.scalars(select(Delivery.turn_id).where(
                Delivery.identity.startswith("slack-answer:"),
            )))
        self.assertEqual(inbox.status, "accepted")
        control, = control
        self.assertEqual(
            self.security.unseal(control.content).decode(),
            "A task is waiting for your answer.\n" + session_url(PUBLIC_URL, "session-1"),
        )
        # The control turn is not staged a second time as a task answer.
        self.assertNotIn(control_turn.id, normal)

        # A retried signed event reuses the same control turn and reply.
        retry = self.inbox("inbox-2")
        async with self.sessions.begin() as db:
            db.add(retry)
        await admit_one(self.runtime, retry)
        self.assertEqual(await self.count(Turn), turns + 1)
        async with self.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(Delivery).where(
                Delivery.identity.startswith("slack-control:"),
            )))), 1)

    async def test_standalone_status_without_a_task_starts_no_conversation(self):
        inbox = self.inbox("inbox-1", ts="1700000009.000001")
        async with self.sessions.begin() as db:
            db.add(inbox)
        sessions, turns = await self.count(Session), await self.count(Turn)
        self.database.submit = AsyncMock()

        await admit_one(self.runtime, inbox)

        self.database.submit.assert_not_awaited()
        self.assertEqual((await self.count(Session), await self.count(Turn)), (sessions, turns))
        self.assertEqual(await self.count(Delivery), 0)
        async with self.sessions() as db:
            self.assertEqual((await db.get(SlackInbox, "inbox-1")).status, "ignored")

    async def test_ordinary_message_and_follow_up_still_submit_to_the_same_task(self):
        first, second = (
            self.inbox("inbox-1", text_value="Do the work.", ts="1700000002.000001"),
            self.inbox("inbox-2", text_value="Please continue.", ts="1700000003.000001"),
        )
        async with self.sessions.begin() as db:
            db.add(self.bind_standalone())
            db.add(first)
            db.add(second)
        self.database.submit = AsyncMock()

        await admit_one(self.runtime, first)
        await admit_one(self.runtime, second)

        self.assertEqual(self.database.submit.await_count, 2)
        self.assertEqual(
            [call.args[1] for call in self.database.submit.await_args_list], ["session-1", "session-1"],
        )
        self.assertEqual(await self.count(SlackThread), 1)
        self.assertEqual(await self.count(Delivery), 0)

    async def test_foreign_status_in_a_private_thread_is_denied_without_a_reply(self):
        inbox = self.inbox("inbox-1", user_id="UBOB")
        async with self.sessions.begin() as db:
            db.add(SlackThread(
                id="thread-private", instance_id=STANDALONE_SLACK_INSTANCE, team_id=TEAM,
                channel_id=CHANNEL, thread_ts=THREAD, session_id="private-1",
            ))
            db.add(inbox)

        await admit_one(self.runtime, inbox)

        async with self.sessions() as db:
            self.assertEqual((await db.get(SlackInbox, "inbox-1")).status, "access_denied")
        self.assertEqual(await self.count(Delivery), 0)

    def test_status_syntax_is_the_existing_command_form(self):
        for prompt in ("status", "/status", "  STATUS  "):
            self.assertEqual(SlackCommand.parse(prompt).name, "status")
        self.assertIsNone(SlackCommand.parse("status please"))
