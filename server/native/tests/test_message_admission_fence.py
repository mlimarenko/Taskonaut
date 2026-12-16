"""Same-user message admission shares the actor fence without weakening revocation."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import event, func, select, update

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphReference,
)
from taskonaut.contracts import NewMessage, RunScope
from taskonaut.database import Database
from taskonaut.graph_wait_deferred import require_wait_actor
from taskonaut.inference_routes import InferenceRoute
from taskonaut.local_account import change_local_account
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Message, Session, Turn, User
from taskonaut.product_schema import register_application_models
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.swarm_models import SwarmMember, SwarmMission

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
MODEL = "test"
GRAPH_ID = "message-admission-fence"


def graph_definition() -> AgentGraphDefinition:
    node = AgentNode(
        id="agent", label="Agent", selection=ModelSelection(model=MODEL), outcomes=("done",),
    )
    return AgentGraphDefinition(
        id=GRAPH_ID, name="Message admission", entry_node_id=node.id, nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
    )


class MessageAdmissionFixture(unittest.IsolatedAsyncioTestCase):
    async def configure(
        self, database_url: str, database_schema: str, *,
        data_dir: Path | None = None, lock_timeout_ms: int | None = None,
    ) -> None:
        if data_dir is None:
            temporary = tempfile.TemporaryDirectory(prefix="message-fence-")
            self.addCleanup(temporary.cleanup)
            data_dir = Path(temporary.name)
        self.security = Security(Fernet.generate_key())
        settings = Settings(
            _env_file=None, data_dir=data_dir, product_mode="standalone",
            database_url=database_url, database_schema=database_schema,
            default_model=MODEL,
            model_routes=[InferenceRoute(alias=MODEL, model=MODEL, transport="litellm")],
        )
        settings.provision_models((MODEL,))
        self.database = Database(settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        if lock_timeout_ms is not None:
            @event.listens_for(self.database.engine.sync_engine, "connect")
            def set_lock_timeout(dbapi_connection, _record):
                cursor = dbapi_connection.cursor()
                cursor.execute(f"SET lock_timeout = '{int(lock_timeout_ms)}ms'")
                cursor.close()
        register_application_models()
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.actor = User(
            id="actor", username="actor", display_name="Actor", password="unused",
            role="admin", enabled=True, auth_version=1,
        )
        self.other = User(
            id="other", username="other", display_name="Other", password="unused",
            role="member", enabled=True, auth_version=1,
        )
        async with self.database.sessions.begin() as db:
            db.add_all([self.actor, self.other])
            await db.flush()
            db.add_all([
                Session(id="s1", owner_id="actor", model=MODEL, visibility="private", surface="web"),
                Session(id="s2", owner_id="actor", model=MODEL, visibility="private", surface="web"),
                Session(id="other-chat", owner_id="other", model=MODEL, visibility="private", surface="web"),
            ])
        definition = graph_definition()
        await self.database.graphs.save(definition, 0, self.actor)
        await self.database.graphs.publish(definition.id, 1, self.actor)
        self.graph = GraphReference(id=definition.id, revision=1)

    def message(self, prompt: str, request_key: str) -> NewMessage:
        return NewMessage(prompt=prompt, request_key=request_key, graph=self.graph)


class CommonMessageAdmissionTests:
    async def test_retry_after_lost_reply_returns_same_turn_once(self):
        first = await self.database.submit(self.actor, "s1", self.message("hello", "retry"))
        repeated = await self.database.submit(self.actor, "s1", self.message("hello", "retry"))
        self.assertEqual(first.id, repeated.id)
        claimed = await self.database.claim_next()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, first.id)
        self.assertIsNone(await self.database.claim_next())
        after_start = await self.database.submit(self.actor, "s1", self.message("hello", "retry"))
        self.assertEqual(after_start.id, first.id)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Message)), 1)

    async def test_role_change_rejects_stale_admission(self):
        async with self.database.sessions.begin() as db:
            row = await db.get(User, "actor", populate_existing=True)
            assert row is not None
            await change_local_account(self.database, db, row, {"role": "member"})
        with self.assertRaises(HTTPException) as raised:
            await self.database.submit(self.actor, "s1", self.message("after role change", "role"))
        self.assertEqual(raised.exception.status_code, 401)
        async with self.database.sessions() as db:
            row = await db.get(User, "actor")
            assert row is not None
            self.assertEqual((row.role, row.auth_version), ("member", 2))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 0)

    async def test_disabled_account_rejects_current_auth_version(self):
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=False))
        with self.assertRaises(HTTPException) as raised:
            await self.database.submit(self.actor, "s1", self.message("after disable", "disabled"))
        self.assertEqual(raised.exception.status_code, 401)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 0)

    async def test_wait_actor_role_pin_rejects_changed_role(self):
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(role="member"))
            with self.assertRaises(PermissionError):
                await require_wait_actor(
                    db, {"actor_id": "actor", "actor_auth_version": 1, "actor_role": "admin"}, "actor",
                )
            await require_wait_actor(
                db, {"actor_id": "actor", "actor_auth_version": 1, "actor_role": "member"}, "actor",
            )

    async def test_revocation_committed_before_admission_rejects_stale_send(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        original_stop = self.database.stop_turns

        async def paused_stop(db, *scope):
            entered.set()
            await release.wait()
            return await original_stop(db, *scope)

        async def revoke():
            async with self.database.sessions.begin() as db:
                row = await db.get(User, "actor", populate_existing=True)
                assert row is not None
                await change_local_account(self.database, db, row, {"role": "member"})

        with patch.object(self.database, "stop_turns", paused_stop):
            revocation = asyncio.create_task(revoke())
            await asyncio.wait_for(entered.wait(), 2)
            submission = asyncio.create_task(
                self.database.submit(self.actor, "s1", self.message("blocked", "revoked")),
            )
            try:
                await asyncio.sleep(0.1)
                self.assertFalse(submission.done())
            finally:
                release.set()
                revocation_outcome, submission_outcome = await asyncio.gather(
                    revocation, submission, return_exceptions=True,
                )
        self.assertNotIsInstance(revocation_outcome, BaseException)
        self.assertIsInstance(submission_outcome, HTTPException)
        self.assertEqual(submission_outcome.status_code, 401)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 0)

    async def test_admission_commit_wins_and_revocation_stops_new_turn(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        original_admit = self.database.swarms.admit
        calls = 0

        async def delayed_admit(db, actor, session_id, body, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return await original_admit(db, actor, session_id, body, **kwargs)

        async def revoke():
            async with self.database.sessions.begin() as db:
                row = await db.get(User, "actor", populate_existing=True)
                assert row is not None
                await change_local_account(self.database, db, row, {"enabled": False})

        with patch.object(self.database.swarms, "admit", delayed_admit):
            admission = asyncio.create_task(
                self.database.submit(self.actor, "s1", self.message("accepted", "wins")),
            )
            await asyncio.wait_for(entered.wait(), 2)
            revocation = asyncio.create_task(revoke())
            try:
                await asyncio.sleep(0.1)
                self.assertFalse(revocation.done())
            finally:
                release.set()
                admission_outcome, revocation_outcome = await asyncio.gather(
                    admission, revocation, return_exceptions=True,
                )
        self.assertNotIsInstance(admission_outcome, BaseException)
        self.assertNotIsInstance(revocation_outcome, BaseException)
        turn = admission_outcome
        self.assertEqual(calls, 1)
        async with self.database.sessions() as db:
            row = await db.get(User, "actor")
            assert row is not None
            self.assertEqual((row.enabled, row.auth_version), (False, 2))
            saved = await db.get(Turn, turn.id)
            assert saved is not None
            self.assertEqual(saved.status, "stopped")


class SQLiteMessageAdmissionTests(CommonMessageAdmissionTests, MessageAdmissionFixture):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="message-fence-sqlite-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        await self.configure(
            f"sqlite+aiosqlite:///{directory / 'test.db'}", "", data_dir=directory,
        )


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class PostgresMessageAdmissionTests(CommonMessageAdmissionTests, MessageAdmissionFixture):
    async def asyncSetUp(self):
        schema = "taskonaut_message_fence_" + uuid4().hex
        with psycopg.connect(POSTGRES, autocommit=True, connect_timeout=5) as admin:
            admin.execute(f'CREATE SCHEMA "{schema}"')
        self.addCleanup(self.drop_schema, schema)
        await self.configure(POSTGRES, schema, lock_timeout_ms=1000)

    def drop_schema(self, schema: str) -> None:
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')

    async def test_concurrent_sends_in_different_chats_share_user_fence(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        original_admit = self.database.swarms.admit
        calls = 0

        async def delayed_admit(db, actor, session_id, body, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
            return await original_admit(db, actor, session_id, body, **kwargs)

        with patch.object(self.database.swarms, "admit", delayed_admit):
            first = asyncio.create_task(
                self.database.submit(self.actor, "s1", self.message("first", "one")),
            )
            await asyncio.wait_for(entered.wait(), 2)
            second = asyncio.create_task(
                self.database.submit(self.actor, "s2", self.message("second", "two")),
            )
            try:
                second_turn = await asyncio.wait_for(second, 2)
            finally:
                release.set()
                first_outcome, = await asyncio.gather(first, return_exceptions=True)
            self.assertNotIsInstance(first_outcome, BaseException)
            first_turn = first_outcome
        self.assertEqual(calls, 2)
        self.assertNotEqual(first_turn.id, second_turn.id)
        async with self.database.sessions() as db:
            turns = list(await db.scalars(select(Turn).order_by(Turn.created_at, Turn.id)))
            self.assertEqual({row.id for row in turns}, {first_turn.id, second_turn.id})
            prompts = {self.security.unseal(row.prompt).decode() for row in turns}
            self.assertEqual(prompts, {"first", "second"})
            self.assertEqual(await db.scalar(select(func.count()).select_from(Message)), 2)
        claimed = []
        for _ in range(3):
            turn = await self.database.claim_next()
            if turn is not None:
                claimed.append(turn.id)
        self.assertCountEqual(claimed, [first_turn.id, second_turn.id])

    async def test_swarm_member_sends_do_not_upgrade_the_actor_fence(self):
        async with self.database.sessions.begin() as db:
            db.add(Session(
                id="mission-root", owner_id="actor", model=MODEL, visibility="shared", surface="web",
            ))
            await db.flush()
            db.add(Turn(
                id="mission-source", session_id="mission-root", actor_id="actor",
                request_key="mission-source", request_fingerprint="mission-source",
                prompt=self.security.seal("team goal"), model=MODEL, status="queued",
                workflow_id="mission-source", connections="[]",
            ))
            await db.flush()
            db.add(SwarmMission(
                id="mission-root", owner_id="actor", auth_version=1, request_key="mission",
                fingerprint="f" * 64, source_turn_id="mission-source",
                goal=self.security.seal("team goal"), connections="[]",
                grants_key=RunScope("mission-root", "mission-source", "actor", MODEL, []).grants_key,
                status="active", generation=1, budget_seconds=0,
            ))
            await db.flush()
            db.add_all([
                SwarmMember(session_id="s1", mission_id="mission-root", name="One", position=0, model=MODEL),
                SwarmMember(session_id="s2", mission_id="mission-root", name="Two", position=1, model=MODEL),
            ])
        both = asyncio.Event()
        original_lock = self.database.swarms.lock
        calls = 0

        async def barrier_lock(db, mission_id, actor=None):
            nonlocal calls
            if actor is not None:
                calls += 1
                if calls == 2:
                    both.set()
                await asyncio.wait_for(both.wait(), 2)
            return await original_lock(db, mission_id, actor)

        with patch.object(self.database.swarms, "lock", barrier_lock):
            first = asyncio.create_task(
                self.database.submit(self.actor, "s1", self.message("member one", "m-one")),
            )
            second = asyncio.create_task(
                self.database.submit(self.actor, "s2", self.message("member two", "m-two")),
            )
            first_turn, second_turn = await asyncio.wait_for(asyncio.gather(first, second), 3)
        self.assertEqual(calls, 2)
        self.assertNotEqual(first_turn.id, second_turn.id)
