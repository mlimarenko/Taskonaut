"""Signed product Slack end to end: task creation, follow-up, status and denial.

Only external boundaries are replaced: Slack identity, the installation snapshot
and the connector catalog. The real SlackEvents intake, conversation binding,
native admission, task-state read and outbox delivery run on a synthetic SQLite
installation, with no Slack request and no model work.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ModelSelection,
)
from taskonaut.agent_graph_models import AgentGraphDraft, AgentGraphRevision
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Delivery, Session, SlackThread, Turn, User
from taskonaut.product_slack import ProductSlack
from taskonaut.product_slack_conversations import SlackConversation
from taskonaut.product_slack_events import SlackEvents, SlackMessage
from taskonaut.product_slack_models import ProductSlackBinding
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.slack_messages import session_url

TEAM, CHANNEL, BOT = "T00000001", "C00000001", "U00000001"
ALICE, BOB = "U00000002", "U00000003"
ROOT_TS, FOLLOW_TS, STATUS_TS = "1700000000.000001", "1700000001.000001", "1700000002.000001"
PUBLIC_URL = "https://taskonaut.example"


def payload(text_value, ts, *, thread_ts=None, user=ALICE, event_id="Ev1", kind="app_mention"):
    event = {
        "type": kind, "text": text_value, "channel": CHANNEL, "ts": ts,
        "user": user, "channel_type": "channel", "event_id": event_id,
    }
    if thread_ts:
        event["thread_ts"] = thread_ts
    return {"type": "event_callback", "team_id": TEAM, "event_id": event_id, "event": event}


class SlackStatusFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from taskonaut.models import Base

        self.security = Security(Fernet.generate_key())
        settings = Settings.model_construct(
            database_url="sqlite+aiosqlite:///:memory:", default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm", roles=("admin", "member"))],
        )
        settings.provision_models(("test",))
        self.database = Database(settings, self.security)
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.database.graphs.resolve = AsyncMock(return_value=self.graph())
        async with self.sessions.begin() as db:
            definition = self.graph()[1]
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
            db.add(User(id="alice", username="alice", display_name="Alice", password="unused",
                        slack_user_id=ALICE))
            db.add(User(id="bob", username="bob", display_name="Bob", password="unused",
                        slack_user_id=BOB))
        self.installed = {
            "instance_id": "install-1", "team_id": TEAM, "user_id": BOT,
            "authority": "authority-1", "enabled": True, "ingress": True, "scopes": [],
        }
        self.slack = object.__new__(ProductSlack)
        self.slack.settings = SimpleNamespace(
            public_url=PUBLIC_URL, slack_bot_enabled=True, slack_session_users="*",
            slack_signing_secret="synthetic", slack_dm_enabled=True, slack_thread_chat_enabled=True,
        )
        self.slack.runtime = SimpleNamespace(
            database=self.database, security=self.security,
            settings=SimpleNamespace(default_model="test"),
            slack_activity=SimpleNamespace(wake=asyncio.Event()),
            product_automation_events=None,
        )
        self.slack.delivery_wakeup = asyncio.Event()
        self.slack.require_installation = AsyncMock()
        self.slack.installation_in = AsyncMock(return_value=self.installed)
        self.slack.connections = SimpleNamespace(
            catalog=AsyncMock(return_value=[]), resolve_grants=AsyncMock(return_value=[]),
        )
        self.slack.store = SimpleNamespace(rows=lambda *_args, **_kwargs: [])
        self.slack.actor = self.actor
        self.events = SlackEvents(self.slack)

    async def asyncTearDown(self):
        await self.engine.dispose()

    @staticmethod
    def graph():
        node = AgentNode(
            id="worker", label="Worker", outcomes=("done",), selection=ModelSelection(model="test"),
        )
        definition = AgentGraphDefinition(
            id="graph", name="Graph", entry_node_id=node.id, nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="done", target_node_id=None),),
        )
        revision = AgentGraphRevision(
            graph_id="graph", revision=1, definition=definition.model_dump_json(),
            digest="d" * 64, author_id="alice",
        )
        return revision, definition, node.id

    async def actor(self, _installed, user_id):
        identity = {ALICE: "alice", BOB: "bob"}[user_id]
        async with self.sessions() as db:
            user = await db.get(User, identity)
        return user, SimpleNamespace(id=identity, authority_version=1)

    async def count(self, model):
        async with self.sessions() as db:
            return await db.scalar(select(func.count()).select_from(model))

    async def turns(self):
        async with self.sessions() as db:
            return list(await db.scalars(select(Turn).order_by(Turn.created_at, Turn.id)))

    async def deliveries(self):
        async with self.sessions() as db:
            return list(await db.scalars(select(Delivery)))

    async def thread(self):
        async with self.sessions() as db:
            return await db.scalar(select(SlackThread))

    async def dispatch(self, status="queued"):
        """Model the worker's claim of the newest turn, an external runtime step."""
        async with self.sessions.begin() as db:
            turn = await db.scalar(select(Turn).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1))
            session = await db.get(Session, turn.session_id)
            session.status, session.active_turn = status, turn.id
        return turn

    async def test_message_creates_a_task_and_follow_up_continues_it(self):
        self.assertEqual(await self.events.receive(payload("Do the work.", ROOT_TS), self.installed), {"ok": True})
        session = await self.session()
        first_turn, = await self.turns()
        self.assertEqual((session.surface, session.visibility), ("slack", "shared"))
        self.assertEqual((first_turn.session_id, first_turn.status), (session.id, "queued"))
        await self.dispatch()
        self.assertEqual((await self.session()).active_turn, first_turn.id)
        self.assertEqual((await self.count(Session), await self.count(SlackThread)), (1, 1))
        self.assertEqual(await self.count(ProductSlackBinding), 1)
        self.assertEqual(len(self.slack.connections.catalog.await_args_list), 1)

        await self.events.receive(
            payload("Please continue.", FOLLOW_TS, thread_ts=ROOT_TS, kind="message", event_id="Ev2"),
            self.installed,
        )
        turns = await self.turns()
        self.assertEqual([turn.session_id for turn in turns], [session.id, session.id])
        await self.dispatch()
        self.assertEqual(await self.count(Session), 1)
        self.assertEqual((await self.thread()).session_id, session.id)
        self.assertEqual((await self.session()).active_turn, turns[1].id)

    async def test_status_in_the_original_thread_forms_the_real_delivery(self):
        await self.events.receive(payload("Do the work.", ROOT_TS), self.installed)
        await self.dispatch()
        session = await self.session()

        await self.events.receive(
            payload("status", STATUS_TS, thread_ts=ROOT_TS, kind="message", event_id="Ev3"), self.installed,
        )
        delivery, = await self.deliveries()
        destination = json.loads(delivery.destination)
        content = json.loads(self.security.unseal(delivery.content))
        self.assertEqual(destination["control"], True)
        self.assertEqual((destination["channel"], destination["thread_ts"]), (CHANNEL, ROOT_TS))
        self.assertEqual(
            content, {"text": "A task is queued in this conversation.\n" + session_url(PUBLIC_URL, session.id)},
        )
        control, = [turn for turn in await self.turns() if turn.workflow_id.startswith("taskonaut-slack-control-")]
        self.assertEqual((control.session_id, control.status), (session.id, "completed"))
        self.assertEqual((await self.session()).active_turn, session.active_turn)

        # A Slack retry of the same message reuses that one control turn and reply.
        await self.events.receive(
            payload("status", STATUS_TS, thread_ts=ROOT_TS, kind="message", event_id="Ev3-retry"), self.installed,
        )
        self.assertEqual(len(await self.deliveries()), 1)
        self.assertEqual(len([turn for turn in await self.turns()
                              if turn.workflow_id.startswith("taskonaut-slack-control-")]), 1)

        # Settlement leaves the session idle. Two later reads name the completed
        # task instead of an empty conversation, and the status reply never
        # becomes the work the next status reports.
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, session.active_turn)
            row = await db.get(Session, session.id)
            turn.status = "completed"
            row.status, row.active_turn = "idle", None
        for ts, event_id in (("1700000003.000001", "Ev4"), ("1700000004.000001", "Ev5")):
            await self.events.receive(
                payload("status", ts, thread_ts=ROOT_TS, kind="message", event_id=event_id), self.installed,
            )
        deliveries = await self.deliveries()
        self.assertEqual(len(deliveries), 3)
        self.assertEqual(
            {json.loads(self.security.unseal(delivery.content))["text"] for delivery in deliveries},
            {
                "A task is queued in this conversation.\n" + session_url(PUBLIC_URL, session.id),
                "The last task completed.\n" + session_url(PUBLIC_URL, session.id),
            },
        )
        self.assertEqual([turn.status for turn in await self.turns() if not turn.workflow_id.startswith(
            "taskonaut-slack-control-",
        )], ["completed"])
        self.assertEqual((await self.session()).active_turn, None)

    async def test_status_never_creates_the_conversation_it_reads(self):
        result = await self.events.receive(
            payload("status", "1700000009.000001", kind="app_mention", event_id="EvNew"), self.installed,
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            (await self.count(Session), await self.count(SlackThread), await self.count(ProductSlackBinding),
             await self.count(Turn), await self.count(Delivery)),
            (0, 0, 0, 0, 0),
        )

    async def test_foreign_status_in_a_private_thread_is_refused_without_delivery(self):
        await self.events.receive(payload("Do the work.", ROOT_TS), self.installed)
        session = await self.session()
        async with self.sessions.begin() as db:
            row = await db.get(Session, session.id)
            row.visibility = "private"
        turns, deliveries = await self.count(Turn), await self.count(Delivery)

        with self.assertRaises(HTTPException) as caught:
            await self.events.receive(
                payload("status", STATUS_TS, thread_ts=ROOT_TS, user=BOB, kind="message", event_id="EvBob"),
                self.installed,
            )
        self.assertEqual(caught.exception.status_code, 404)
        self.assertEqual((await self.count(Turn), await self.count(Delivery)), (turns, deliveries))

    async def test_authorized_historical_source_still_binds(self):
        self.events.conversations.bind = AsyncMock(return_value=None)
        message = SlackMessage.parse(
            payload("status", STATUS_TS, kind="app_mention", event_id="EvHist"), {}, self.installed,
        )
        actor, principal = await self.actor(self.installed, ALICE)
        result = await self.events._admit(
            message, SlackConversation(source={"paused": False}), actor, principal, self.installed,
        )
        self.assertEqual(result, {"ok": True, "review_required": True})
        self.events.conversations.bind.assert_awaited_once()

    async def session(self):
        async with self.sessions() as db:
            return await db.scalar(select(Session))
