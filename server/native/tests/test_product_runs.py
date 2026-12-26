"""Run-scoped admission, cancellation and reads over native turns.

The root lineage is the admitted graph root plus steering inputs and delegated
child sessions. A neighbouring root in the same conversation must keep its own
state, and another person's private run must not be readable.
"""

import asyncio
import copy
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import psycopg
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from sqlalchemy import event, func, select, text
from test_graph_historical_integrity import OLD_GRAPH, historical_digest

from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from taskonaut.agent_graph_api import routes as graph_routes
from taskonaut.agent_graph_contracts import GraphReference
from taskonaut.agent_graph_delivery_return import CHILD
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRun,
)
from taskonaut.contracts import NewMessage
from taskonaut.database import Database
from taskonaut.delegation_models import DelegatedSession
from taskonaut.effects import confirm_effect
from taskonaut.goal_models import Goal
from taskonaut.message_source_repair import repair_page
from taskonaut.message_sources import REFERENCE, REFERENCE_END
from taskonaut.models import (
    Artifact,
    Base,
    Effect,
    Event,
    Message,
    MessageSource,
    ProductTurnAuthority,
    Session,
    SessionPreference,
    SlackThread,
    Turn,
    User,
)
from taskonaut.product_identity import ProductPrincipal
from taskonaut.product_machine import MachineOutputDenied
from taskonaut.product_routes import CIPHER_CHARS, SEARCH_BATCH, ProductReadService, Reader, SearchTarget
from taskonaut.product_routes import routes as history_routes
from taskonaut.product_runs import routes
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.swarm_models import SwarmMember, SwarmMission


def deadline(hours: int = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def admission(turn_id: str, root: str, graph: str = "graph", revision: int = 3) -> AgentGraphAdmission:
    return AgentGraphAdmission(
        turn_id=turn_id, root_turn_id=root, graph_id=graph, revision=revision,
        revision_digest="a" * 64, manifest="{}", routes="{}",
        manifest_digest="b" * 64, deadline=deadline(),
    )


def turn(turn_id: str, session: str, status: str = "running", actor: str = "owner") -> Turn:
    return Turn(
        id=turn_id, session_id=session, actor_id=actor, request_key=turn_id,
        request_fingerprint=turn_id, prompt="fixture", model="test", status=status,
        workflow_id="workflow-" + turn_id,
    )


class RunFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self, *, database_url="", database_schema=""):
        directory = tempfile.TemporaryDirectory(prefix="product-runs-")
        self.addCleanup(directory.cleanup)
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name), product_mode="standalone",
            database_url=database_url, database_schema=database_schema,
        )
        self.security = Security(Fernet.generate_key())
        self.database = Database(self.settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.admin = User(id="admin", role="admin", enabled=True)
        self.owner = User(
            id="owner", username="owner", display_name="Owner",
            password="unused", role="member", enabled=True, auth_version=1,
        )
        self.other = User(
            id="other", username="other", display_name="Other",
            password="unused", role="member", enabled=True, auth_version=1,
        )
        self.client = AsyncMock()
        handle = SimpleNamespace(cancel=AsyncMock())
        self.client.get_workflow_handle = Mock(return_value=handle)
        self.connect = AsyncMock(return_value=self.client)
        await self.seed(
            [self.owner, self.other],
            [
                Session(
                    id="session-a", owner_id="owner", model="test", visibility="private",
                    status="running", active_turn="run-a",
                ),
                Session(id="session-b", owner_id="other", model="test", visibility="private"),
                Session(
                    id="child-a", owner_id="owner", model="test", visibility="private",
                    status="running", active_turn="child-turn",
                ),
            ],
            [
                turn("run-a", "session-a", "running"),
                turn("run-b", "session-a", "queued"),
                turn("child-turn", "child-a", "running"),
                turn("run-c", "session-b", "running", actor="other"),
            ],
            [admission("run-a", "run-a"), admission("child-turn", "child-turn")],
            [DelegatedSession(
                session_id="child-a", parent_session_id="session-a",
                parent_turn_id="run-a", initial_turn_id="child-turn", actor_id="owner",
                tool_call_id="call", fingerprint="f" * 64, grants="[]", depth=1,
                name="Child", avatar=0,
            )],
        )

    async def seed(self, *groups):
        """Insert fixtures in dependency order; SQLite enforces every foreign key."""
        async with self.database.sessions.begin() as db:
            for group in groups:
                db.add_all(group)
                await db.flush()

    def app(self, actor: User) -> FastAPI:
        runtime = SimpleNamespace(database=self.database, connect=self.connect, settings=self.settings)

        async def current() -> User:
            return actor

        app = FastAPI()
        app.include_router(routes(runtime, current))
        app.include_router(graph_routes(runtime, current))
        return app

    async def request(self, actor: User, method: str, path: str, **kwargs):
        async with AsyncClient(
            transport=ASGITransport(app=self.app(actor)), base_url="http://test",
        ) as client:
            return await client.request(method, path, **kwargs)


class RunCancelTests(RunFixture):
    async def graph_run(self):
        graph = {**copy.deepcopy(OLD_GRAPH), "id": "graph"}
        definition = json.dumps(graph)
        await self.seed(
            [AgentGraphDraft(id="graph", version=1, definition=definition, published_revision=1)],
            [AgentGraphPublication(graph_id="graph", revision=1, definition=definition,
                                   digest=historical_digest(graph), author_id="owner")],
            [AgentGraphRun(turn_id="run-a", node_id="worker", visit=1, transitions=0, state="active")],
        )

    async def test_acknowledged_starting_stop_retires_and_retains_audit(self):
        await self.graph_run()
        await self.seed(
            [admission("run-b", "run-b")],
            [AgentGraphRun(turn_id="run-b", node_id="worker", visit=1, transitions=0, state="active")],
        )
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "run-a")).status = "starting"
        await self.database.stop(self.owner, "session-a")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "run-b")).status, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "run-b")).state, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "active")
            self.assertEqual((await db.get(Session, "session-a")).active_turn, "run-a")
        self.owner.role = "admin"
        path = "/api/settings/agent-graphs/graph/retire"
        self.assertEqual((await self.request(self.owner, "POST", path)).status_code, 409)
        await self.database.stopped("run-a")
        self.assertEqual((await self.request(self.owner, "POST", path)).status_code, 204)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "stopped")
            self.assertEqual((await db.get(Turn, "run-a")).status, "stopped")
            self.assertIsNone((await db.get(Session, "session-a")).active_turn)
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "run-a"))
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "run-b"))
            self.assertTrue(json.loads((await db.get(AgentGraphDraft, "graph")).definition)["retired"])

    async def test_acknowledged_stop_keeps_confirmed_and_late_effects(self):
        await self.graph_run()
        async with self.database.sessions.begin() as db:
            db.add_all([
                Effect(id="confirmed", session_id="session-a", turn_id="run-a", actor_id="owner",
                       tool_name="write", arguments="{}", fingerprint="confirmed", state="confirmed"),
                Effect(id="late", session_id="session-a", turn_id="run-a", actor_id="owner",
                       tool_name="write", arguments="{}", fingerprint="late", state="pending"),
            ])
        await self.database.stop(self.owner, "session-a")
        await self.database.stopped("run-a")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Effect, "late")).state, "failed")
        await confirm_effect(self.database, "late")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Effect, "confirmed")).state, "confirmed")
            self.assertEqual((await db.get(Effect, "late")).state, "confirmed")

    async def test_acknowledgement_of_old_turn_keeps_live_continuation(self):
        await self.graph_run()
        async with self.database.sessions.begin() as db:
            original = await db.get(Turn, "run-a")
            original.status = "stopped"
            original.created_at = "2026-01-01T00:00:00+00:00"
            continuation = turn("resume", "session-a", "running")
            continuation.created_at = "2026-01-02T00:00:00+00:00"
            db.add(continuation)
            await db.flush()
            db.add(admission("resume", "run-a"))
            (await db.get(Session, "session-a")).active_turn = "resume"
        await self.database.stopped("run-a")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "active")
            self.assertEqual((await db.get(Turn, "resume")).status, "running")
            self.assertEqual((await db.get(Session, "session-a")).active_turn, "resume")
        with self.assertRaises(HTTPException) as active:
            await self.database.graphs.retire("graph", self.admin)
        self.assertEqual(active.exception.status_code, 409)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "resume")).status = "stopped"
        await self.database.stopped("resume")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "stopped")
        await self.database.graphs.retire("graph", self.admin)

    async def test_acknowledgement_preserves_an_accepted_answer(self):
        await self.graph_run()
        async with self.database.sessions.begin() as db:
            saved = await db.get(Turn, "run-a")
            saved.status = "saving"
            saved.result_accepted = True
        await self.database.stopped("run-a")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "run-a")).status, "completed")
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "active")

    async def test_acknowledgement_leaves_another_active_run_protected(self):
        await self.graph_run()
        await self.seed(
            [admission("run-c", "run-c")],
            [AgentGraphRun(turn_id="run-c", node_id="worker", visit=1, transitions=0, state="active")],
        )
        await self.database.stop(self.owner, "session-a")
        await self.database.stopped("run-a")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "run-c")).state, "active")
            self.assertEqual((await db.get(Turn, "run-c")).status, "running")
        with self.assertRaises(HTTPException) as active:
            await self.database.graphs.retire("graph", self.admin)
        self.assertEqual(active.exception.status_code, 409)

    async def test_only_current_owner_failure_releases_graph_and_keeps_audit(self):
        await self.graph_run()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "run-a")).status = "resumed"
            (await db.get(Turn, "run-b")).status = "running"
            (await db.get(Session, "session-a")).active_turn = "run-b"
            db.add(admission("run-b", "run-a"))
        await self.database.fail("run-a", "Synthetic late failure")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "active")
            self.assertEqual((await db.get(Session, "session-a")).active_turn, "run-b")
        with self.assertRaises(HTTPException) as active:
            await self.database.graphs.retire("graph", self.admin)
        self.assertEqual(active.exception.status_code, 409)
        await self.database.fail("run-b", "Synthetic settled failure", only_unsettled=True)
        await self.database.graphs.retire("graph", self.admin)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "blocked")
            failed = await db.get(Turn, "run-b")
            self.assertEqual((failed.status, failed.error), ("failed", "Synthetic settled failure"))
            self.assertIsNone((await db.get(Session, "session-a")).active_turn)
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "run-b"))

    async def test_cancel_stops_one_lineage_without_the_session_queue(self):
        result = await self.database.cancel_run(self.owner, "run-a")
        self.assertEqual(set(result.turn_ids), {"run-a", "child-turn"})
        self.assertEqual(
            set(result.workflow_ids), {"workflow-run-a", "workflow-child-turn"},
        )
        async with self.database.sessions() as db:
            states = {
                item.id: item.status for item in await db.scalars(
                    select(Turn).where(
                        Turn.id.in_(["run-a", "run-b", "child-turn", "run-c"]),
                    )
                )
            }
            session = await db.get(Session, "session-a")
            child = await db.get(Session, "child-a")
        self.assertEqual(states, {
            "run-a": "stopped", "run-b": "queued",
            "child-turn": "stopped", "run-c": "running",
        })
        self.assertEqual(session.status, "stopped")
        self.assertEqual(child.status, "stopped")

    async def test_cancel_does_not_touch_a_neighbour_while_root_waits(self):
        await self.seed(
            [Session(id="session-wait", owner_id="owner", model="test", visibility="private")],
            [
                turn("wait-root", "session-wait", "running"),
                turn("neighbour", "session-wait", "queued"),
            ],
            [admission("wait-root", "wait-root")],
        )
        result = await self.database.cancel_run(self.owner, "wait-root")
        self.assertEqual(set(result.turn_ids), {"wait-root"})
        async with self.database.sessions() as db:
            neighbour = await db.get(Turn, "neighbour")
            session = await db.get(Session, "session-wait")
        self.assertEqual(neighbour.status, "queued")
        self.assertEqual(session.status, "idle")

    async def test_failed_graph_settlement_rolls_back_queued_run_cancellation(self):
        await self.seed(
            [admission("run-b", "run-b")],
            [AgentGraphRun(turn_id="run-b", node_id="worker", visit=1, transitions=0, state="active")],
        )
        settle = self.database.graphs.settle_cancelled_queued

        async def fail_before_commit(db, turn_ids):
            await settle(db, turn_ids)
            raise RuntimeError("Interrupted cancellation")

        with (
            patch.object(self.database.graphs, "settle_cancelled_queued", fail_before_commit),
            self.assertRaisesRegex(RuntimeError, "^Interrupted cancellation$"),
        ):
            await self.database.cancel_run(self.owner, "run-b")
        async with self.database.sessions() as db:
            saved = await db.get(Turn, "run-b")
            self.assertEqual(saved.status, "queued")
            self.assertIsNone(saved.finished_at)
            self.assertEqual((await db.get(AgentGraphRun, "run-b")).state, "active")

        result = await self.database.cancel_run(self.owner, "run-b")
        self.assertEqual(result.turn_ids, ("run-b",))
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "run-b")).status, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "run-b")).state, "stopped")
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "run-b"))

    async def test_private_run_of_another_person_is_not_cancellable(self):
        with self.assertRaises(HTTPException) as error:
            await self.database.cancel_run(self.owner, "run-c")
        self.assertEqual(error.exception.status_code, 404)

    async def test_repeated_cancel_reports_no_second_stop(self):
        await self.database.cancel_run(self.owner, "run-a")
        result = await self.database.cancel_run(self.owner, "run-a")
        self.assertEqual(result.turn_ids, ())
        self.assertEqual(result.workflow_ids, ())

    async def test_cancel_route_fences_the_stopped_workflow(self):
        response = await self.request(self.owner, "POST", "/api/product/runs/run-a/cancel")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {
            "run_id": "run-a", "cancelled": True, "stopped_turns": 2,
            "awaiting_cancellation": True,
        })
        self.client.get_workflow_handle.assert_called()
        self.assertTrue(
            self.client.get_workflow_handle.return_value.cancel.await_count >= 1,
        )


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "Disposable PostgreSQL is not configured")
class RunCancelPostgresTests(RunFixture):
    async def asyncSetUp(self):
        url = os.environ["TASKONAUT_TEST_POSTGRES"]
        schema = "taskonaut_run_cancel_" + uuid4().hex
        name = sql.Identifier(schema)
        admin = await self.enterAsyncContext(
            await psycopg.AsyncConnection.connect(url, autocommit=True, connect_timeout=5)
        )
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        self.addAsyncCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(name))
        await super().asyncSetUp(database_url=url, database_schema=schema)

    async def cancel_while_locked(self, root, prepare):
        async with (
            asyncio.timeout(10),
            asyncio.TaskGroup() as group,
            self.database.sessions.begin() as writer,
        ):
            await prepare(writer)
            blocker = await writer.scalar(select(func.pg_backend_pid()))
            pending = group.create_task(self.database.cancel_run(self.owner, root))
            # Release only once the real cancellation is waiting on this writer.
            while not pending.done():
                if await writer.scalar(text("""
                    SELECT EXISTS (
                        SELECT FROM pg_locks
                        WHERE NOT granted AND :blocker = ANY(pg_blocking_pids(pid))
                    )
                """), {"blocker": blocker}):
                    break
            else:
                self.fail("Cancellation did not wait for the concurrent turn update.")
        return pending.result()

    async def test_cancel_stops_a_correction_requeued_while_waiting(self):
        correction = turn("correction", "session-a", "steering")
        correction.parent_turn = "run-a"
        await self.seed(
            [correction],
            [admission("correction", "correction")],
            [AgentGraphRun(turn_id="correction", node_id="worker", visit=1, transitions=0, state="active")],
        )

        async def requeue(db):
            @asynccontextmanager
            async def transaction(_):
                yield db

            with patch.object(self.database, "_admission_session", transaction):
                await self.database.steering_receipt("correction", None)
            await db.flush()

        cancelled = await self.cancel_while_locked("run-a", requeue)
        self.assertIn("correction", cancelled.turn_ids)
        async with self.database.sessions() as db:
            saved = await db.get(Turn, "correction")
            self.assertIsNone(saved.parent_turn)
            self.assertEqual(saved.status, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "correction")).state, "stopped")
            self.assertEqual((await db.get(Turn, "run-b")).status, "queued")

    async def test_cancel_keeps_graph_owned_by_concurrent_dispatch(self):
        await self.seed(
            [Session(id="dispatch", owner_id="owner", model="test", visibility="private")],
            [turn("dispatch-root", "dispatch", "queued")],
            [admission("dispatch-root", "dispatch-root")],
            [AgentGraphRun(turn_id="dispatch-root", node_id="worker", visit=1, transitions=0, state="active")],
        )

        async def claim(db):
            @asynccontextmanager
            async def transaction():
                yield db

            with patch.object(self.database.sessions, "begin", transaction):
                claimed = await self.database.claim_next()
            self.assertEqual((claimed.id, claimed.status), ("dispatch-root", "starting"))

        cancelled = await self.cancel_while_locked("dispatch-root", claim)
        self.assertEqual(cancelled.turn_ids, ("dispatch-root",))
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "dispatch-root")).status, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "dispatch-root")).state, "active")
            self.assertEqual((await db.get(Session, "dispatch")).active_turn, "dispatch-root")
        await self.database.stopped("dispatch-root")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "dispatch-root")).state, "stopped")


class QueuedSettlementTests(RunFixture):
    async def test_settle_cancelled_queued_keeps_owner_runs(self):
        await self.seed(
            [turn("resume", "session-a", "queued"), turn("claimed", "session-b", "starting")],
            [admission("resume", "run-a"), admission("run-b", "run-b"), admission("claimed", "claimed")],
            [
                AgentGraphRun(turn_id="run-a", node_id="worker", visit=1, transitions=0, state="active"),
                AgentGraphRun(turn_id="run-b", node_id="worker", visit=1, transitions=0, state="active"),
                AgentGraphRun(turn_id="claimed", node_id="worker", visit=1, transitions=0, state="active"),
            ],
        )
        async with self.database.sessions.begin() as db:
            # The caller may observe these already stopped by another
            # cancellation: a resumed continuation and a claimed turn.
            (await db.get(Turn, "resume")).status = "stopped"
            (await db.get(Turn, "claimed")).status = "stopped"
            (await db.get(Turn, "run-b")).status = "stopped"
            (await db.get(Session, "session-b")).active_turn = "claimed"
        async with self.database.sessions.begin() as db:
            await self.database.graphs.settle_cancelled_queued(
                db, ["resume", "claimed", "run-b"],
            )
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "active")
            self.assertEqual((await db.get(AgentGraphRun, "claimed")).state, "active")
            self.assertEqual((await db.get(AgentGraphRun, "run-b")).state, "stopped")
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "run-b"))


class RunStatusTests(RunFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.seed(
            [Session(id="session-shared", owner_id="owner", model="test", visibility="shared")],
            [turn("wait-turn", "session-shared", "waiting")],
        )
        async with self.database.sessions.begin() as db:
            waiting = await db.get(Turn, "wait-turn")
            waiting.preparation = self.security.seal("{}")
            shared = await db.get(Session, "session-shared")
            shared.active_turn = "wait-turn"
            shared.status = "waiting"

    async def test_status_advertises_only_available_actions(self):
        running = await self.request(self.owner, "GET", "/api/product/runs/run-b")
        self.assertEqual(running.status_code, 200)
        self.assertEqual(running.json()["state"], "queued")
        self.assertEqual(running.json()["actions"], ["cancel"])
        self.assertIsNone(running.json()["graph"])
        waiting = await self.request(self.owner, "GET", "/api/product/runs/wait-turn")
        self.assertEqual(waiting.status_code, 200)
        self.assertEqual(waiting.json()["status"], "waiting")
        self.assertTrue(waiting.json()["checkpoint"])
        self.assertEqual(waiting.json()["actions"], ["cancel", "resume"])

    async def test_a_shared_reader_sees_no_run_controls(self):
        response = await self.request(self.other, "GET", "/api/product/runs/wait-turn")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["actions"], [])

    async def test_a_private_run_is_not_visible_to_another_person(self):
        response = await self.request(self.other, "GET", "/api/product/runs/run-b")
        self.assertEqual(response.status_code, 404)


class HistoryMessagePageTests(RunFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = ProductReadService(SimpleNamespace(database=self.database, product_identity=None))
        messages = [
            Message(session_id="session-a", turn_id="run-a", author_id="owner", role="user",
                    identity=f"history-{i}", content=self.security.seal(f"body-{i}"))
            for i in range(6)
        ]
        messages.append(Message(
            session_id="session-b", turn_id="run-c", author_id="other", role="user",
            identity="foreign-history", content=self.security.seal("foreign"),
        ))
        await self.seed(messages, [
            MessageSource(message_identity=row.identity, kind="web", mirror=True,
                          data=self.security.seal({"kind": "web"}))
            for row in messages
        ])

    def source_reads(self):
        reads = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().lower().startswith("select") and "taskonaut_message_sources" in statement.lower():
                reads.append((statement, parameters))

        event.listen(self.database.engine.sync_engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.database.engine.sync_engine, "before_cursor_execute", capture)
        return reads

    async def test_source_reads_are_batched_and_limited_to_the_returned_page(self):
        reads = self.source_reads()
        counts = []
        for limit in (1, 3, 5):
            reads.clear()
            page = await self.service.messages(Reader(self.owner), "session-a", "native", limit=limit)
            self.assertEqual([row["content"] for row in page["messages"]],
                             [f"body-{i}" for i in range(limit)])
            self.assertTrue(page["has_more"])
            self.assertEqual(page["next_offset"], limit)
            counts.append(len(reads))
            parameters = [value for _, values in reads for value in values]
            self.assertNotIn(f"history-{limit}", parameters)
            self.assertNotIn("foreign-history", parameters)
        self.assertEqual(counts, [1, 1, 1], f"MessageSource SELECT counts by limit 1, 3, 5: {counts}")

    async def test_search_reads_only_admitted_sources_and_keeps_latest_valid_match(self):
        async with self.database.sessions.begin() as db:
            (await db.get(MessageSource, "history-5")).data = self.security.seal("not json")
        reads = self.source_reads()
        result = await self.service.native_search(Reader(self.owner), "BODY", limit=10, offset=0)
        self.assertTrue(result["search_limited"])
        self.assertEqual([(row["id"], row["match"]["snippet"]) for row in result["sessions"]],
                         [("session-a", "body-4")])
        self.assertEqual(len(reads), 1)
        self.assertCountEqual(reads[0][1], [f"history-{i}" for i in range(6)])

    async def test_search_stops_before_reading_sources_outside_either_budget(self):
        async with self.database.sessions() as db:
            size = len(await db.scalar(select(Message.content).where(Message.identity == "history-5")))
        reads = self.source_reads()
        for budget, limit in (("SEARCH_ROWS", 2), ("SEARCH_BYTES", 2 * size)):
            with self.subTest(budget=budget), patch(f"taskonaut.product_routes.{budget}", limit):
                reads.clear()
                result = await self.service.native_search(Reader(self.owner), "body-3", limit=10, offset=0)
                self.assertEqual(result["sessions"], [])
                self.assertTrue(result["search_limited"])
                self.assertEqual(len(reads), 1)
                self.assertCountEqual(reads[0][1], ["history-5", "history-4"])

    async def test_search_rechecks_live_access_between_partitions(self):
        await self.seed([
            Message(session_id="session-a", turn_id="run-a", role="assistant",
                    identity=f"recent-{i}", content=self.security.seal("recent"))
            for i in range(SEARCH_BATCH)
        ])
        reads = self.source_reads()
        original = self.database.allowed_session

        async def revoke_after_first_read(*args, **kwargs):
            if reads:
                raise MachineOutputDenied()
            return await original(*args, **kwargs)

        with patch.object(self.database, "allowed_session", revoke_after_first_read):
            result = await self.service.native_search(Reader(self.owner), "body", limit=10, offset=0)
        self.assertEqual(result["sessions"], [])
        self.assertEqual(len(reads), 1)
        self.assertCountEqual(reads[0][1], [f"recent-{i}" for i in range(SEARCH_BATCH)])

    async def test_oversized_ciphertext_is_skipped_before_loading_provenance(self):
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Message).where(Message.identity == "history-4"))
            row.content = self.security.seal("x" * CIPHER_CHARS)
        reads = self.source_reads()
        reader = Reader(self.owner)
        page = await self.service.messages(reader, "session-a", "native", offset=4)
        oversized, last = page["messages"]
        self.assertTrue(oversized["content_unavailable"])
        self.assertEqual(last["content"], "body-5")
        result = await self.service.native_search(reader, "body-3", limit=10, offset=0)
        self.assertTrue(result["search_limited"])
        self.assertEqual(result["sessions"][0]["match"]["snippet"], "body-3")
        self.assertEqual(len(reads), 2)
        for _, parameters in reads:
            self.assertNotIn("history-4", parameters)

    async def test_verified_slack_reference_is_not_public_or_searchable(self):
        actor = User(id="slack:T1:U1", username="slack", display_name="Slack", password="unused", role="member")
        admitted = turn("slack-run", "session-a", actor=actor.id)
        context = {"team_id": "T1", "channel_id": "C1", "thread_ts": "1.0", "message_ts": "2.0"}
        admitted.request_key = "slack-message:" + hashlib.sha256(json.dumps(["T1", "C1", "2.0"]).encode()).hexdigest()
        thread = SlackThread(instance_id="workspace", session_id="session-a", team_id="T1",
                             channel_id="C1", thread_ts="1.0")
        content = "authored" + REFERENCE + json.dumps(context) + REFERENCE_END
        await self.seed([actor], [admitted, thread], [
            Message(session_id="session-a", turn_id=admitted.id, author_id=actor.id, role="user",
                    identity=f"user:{admitted.id}", content=self.security.seal(content))
        ])
        reader = Reader(self.owner)
        page = await self.service.messages(reader, "session-a", "native", offset=6)
        message, = page["messages"]
        self.assertEqual((message["content"], message["source"], message["source_timestamp"]),
                         ("authored", "slack", "2.0"))
        result = await self.service.native_search(reader, "message_ts", limit=10, offset=0)
        self.assertFalse(result["search_limited"])
        self.assertEqual(result["sessions"], [])
        preview = await repair_page(self.database)
        self.assertEqual(preview["messages"], [
            {"message_id": message["id"], "session_id": "session-a", "action": "repair"},
        ])
        self.assertEqual((await repair_page(self.database, apply=True))["messages"], preview["messages"])
        self.assertEqual((await repair_page(self.database))["messages"], [])
        repaired = await self.service.messages(reader, "session-a", "native", offset=6)
        self.assertEqual(repaired, page)

    async def test_bad_rows_do_not_hide_healthy_neighbors(self):
        async with self.database.sessions.begin() as db:
            (await db.get(MessageSource, "history-1")).data = "not-a-fernet-token"
            (await db.get(MessageSource, "history-2")).data = self.security.seal("not json")
            row = await db.scalar(select(Message).where(Message.identity == "history-3"))
            row.content = "not-a-fernet-token"
        page = await self.service.messages(Reader(self.owner), "session-a", "native", limit=5)
        rows = page["messages"]
        self.assertEqual([row["content"] for row in rows], ["body-0", "", "", "", "body-4"])
        self.assertEqual([row.get("content_unavailable", False) for row in rows],
                         [False, True, True, True, False])
        self.assertEqual([rows[0]["author_name"], rows[4]["author_name"]], ["Owner", "Owner"])
        self.assertTrue(page["has_more"])

    async def test_inaccessible_session_does_not_read_provenance(self):
        reads = self.source_reads()
        with self.assertRaises(HTTPException) as denied:
            await self.service.messages(Reader(self.owner), "session-b", "native")
        self.assertEqual(denied.exception.status_code, 404)
        self.assertEqual(reads, [])


class SessionPlacementTests(RunFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = ProductReadService(Mock(spec_set=["database", "product_identity"], database=self.database, product_identity=None))
        await self.seed(
            [Session(id="leaf", owner_id="owner", model="test", visibility="private", updated_at=deadline())],
            [turn("leaf-turn", "leaf", "completed")],
            [DelegatedSession(
                session_id="leaf", parent_session_id="child-a", parent_turn_id="child-turn",
                initial_turn_id="leaf-turn", actor_id="owner", tool_call_id="leaf-call",
                fingerprint="f" * 64, grants="[]", depth=2, name="Leaf", avatar=0,
            )],
            [
                SessionPreference(user_id="owner", session_id="leaf", pinned=True),
                SessionPreference(user_id="owner", session_id="child-a", folder="Review"),
            ],
        )

    async def test_history_statuses_only_describe_requested_turns_in_the_visible_session(self):
        app = FastAPI()
        app.include_router(history_routes(self.service.runtime, lambda: self.owner))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/history/sessions/session-a"
            original = (await client.get(path, params={"source": "native"})).json()
            self.assertEqual(set(original), {"session"})
            query = {"source": "native", "turn_id": ["run-b", "run-c", "missing", "run-b"]}
            response = await client.get(path, params=query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json(), original | {"turn_statuses": [{"id": "run-b", "status": "queued"}]})
            async with self.database.sessions.begin() as db:
                (await db.get(Turn, "run-a")).status = "failed"
                (await db.get(Turn, "run-b")).status = "running"
                (await db.get(Session, "session-a")).active_turn = "run-b"
            query["turn_id"] = ["run-a", "run-b"]
            snapshot = (await client.get(path, params=query)).json()
            self.assertEqual(snapshot["session"]["active_turn"], "run-b")
            self.assertCountEqual(snapshot["turn_statuses"], [
                {"id": "run-a", "status": "failed"}, {"id": "run-b", "status": "running"},
            ])
            child = await client.get("/api/history/sessions/child-a", params={
                "source": "native", "turn_id": ["child-turn", "run-a"],
            })
            self.assertEqual(set(child.json()), {"session", "turn_statuses"})
            self.assertEqual(child.json()["turn_statuses"], [{"id": "child-turn", "status": "running"}])
            self.assertEqual((await client.get("/api/history/sessions/session-b", params=query)).status_code, 404)
            self.assertEqual((await client.get(path, params=query | {"source": "legacy"})).status_code, 422)
            for invalid in ([""], ["x" * 37], ["run-a"] * 101):
                self.assertEqual((await client.get(path, params=query | {"turn_id": invalid})).status_code, 422)

    async def test_history_routes_expose_only_the_canonical_legacy_surface(self):
        app = FastAPI()
        app.include_router(history_routes(self.service.runtime, lambda: self.owner))
        paths = set(app.openapi()["paths"])
        self.assertTrue({
            "/api/history/sessions/{run_id}/messages",
            "/api/history/sessions/{run_id}/messages/{message_id}",
            "/api/history/sessions/{run_id}/children",
            "/api/history/sessions/{run_id}/read",
        } <= paths)
        self.assertFalse(any(path.startswith("/api/product/sessions") for path in paths))
        self.assertNotIn("/api/product/search", paths)
        self.assertNotIn("/api/product/folders", paths)

    async def test_personal_placement_keeps_authorized_ancestry_outside_the_page(self):
        service = self.service
        page = await service.listing(Reader(self.owner), source="native", limit=1)
        self.assertEqual([row["id"] for row in page["sessions"]], ["leaf"])
        self.assertEqual([row["id"] for row in page["ancestors"]], ["child-a", "session-a"])
        self.assertTrue(page["has_more"])
        other = await service.listing(Reader(self.other), source="native")
        self.assertEqual([row["id"] for row in other["sessions"]], ["session-b"])
        self.assertEqual(other["ancestors"], [])
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session-a")).deleted = True
        page = await service.listing(Reader(self.owner), source="native", limit=1)
        self.assertEqual([row["id"] for row in page["ancestors"]], ["child-a"])

    async def test_root_title_search_pages_only_active_visible_roots(self):
        service = self.service
        reader = Reader(self.owner)
        async with self.database.sessions.begin() as db:
            for key in ("child-a", "leaf", "session-a", "session-b"):
                session = await db.get(Session, key)
                assert session is not None
                session.title = "Scope 50%_A"
            db.add_all([
                Session(id=key, owner_id="owner", model="test", visibility="private", updated_at=deadline(1),
                        title=title, archived=key == "archived")
                for key, title in (("archived", "Scope 50%_A"), ("second", "Scope 50%_A"), ("other", "Scope 500BA"))
            ])
        await self.seed(
            [turn("other-turn", "other", "completed")],
            [Message(session_id="other", turn_id="other-turn", role="assistant", identity="only-in-message",
                     content=self.security.seal("Scope 50%_A"))],
        )
        first = await service.listing(reader, source="native", query="50%_a", target="root_titles", limit=1)
        self.assertEqual([row["id"] for row in first["sessions"]], ["second"])
        self.assertIsNone(first["search_limits"])
        self.assertTrue(first["has_more"])
        cursor = first["next_cursor"]
        second = await service.listing(reader, source="native", query="50%_a", target="root_titles", limit=1, cursor=cursor)
        self.assertEqual([row["id"] for row in second["sessions"]], ["session-a"])
        self.assertFalse(second["has_more"])
        changes: list[tuple[str, SearchTarget]] = [("50%_a", "all"), ("50", "root_titles"), ("50%_a", "personal_root_titles")]
        for query, target in changes:
            with self.assertRaises(HTTPException) as invalid:
                await service.listing(reader, source="native", query=query, target=target, cursor=cursor)
            self.assertEqual(invalid.exception.status_code, 422)

        async with self.database.sessions.begin() as db:
            shared = await db.get(Session, "session-b")
            assert shared is not None
            shared.visibility = "shared"
        broad = await service.listing(reader, source="native", query="50%_a", target="root_titles")
        self.assertIn("session-b", [row["id"] for row in broad["sessions"]])
        own = await service.listing(reader, source="native", query="50%_a", target="personal_root_titles", limit=2)
        self.assertEqual([row["id"] for row in own["sessions"]], ["second", "session-a"])
        self.assertFalse(own["has_more"])

    async def test_automation_chat_search_paginates_eligible_destinations_and_resolves_saved_ids(self):
        async with self.database.sessions.begin() as db:
            for key in ("child-a", "leaf", "session-a", "session-b"):
                row = await db.get(Session, key)
                assert row is not None
                row.title = "Plan 50%_A"
                row.updated_at = deadline(2)
                if key != "leaf":
                    row.visibility = "shared"
        await self.seed(
            [Session(id=key, owner_id="owner", model="test", title="Plan 50%_A", updated_at=deadline(hours),
                     visibility=visibility, archived=key == "archived", deleted=key == "deleted",
                     surface="slack" if key == "slack" else "web")
             for key, hours, visibility in (
                 ("archived", 3, "shared"), ("deleted", 3, "shared"), ("slack", 3, "shared"),
                 ("delivery", 3, "shared"), ("first", 1, "shared"), ("second", -1, "shared"),
                 ("private", -1, "private"),
             )],
            [turn("delivery-turn", "delivery", "completed")],
            [Event(session_id="delivery", turn_id="delivery-turn", kind=CHILD, identity="delivery", content="sealed"),
             SwarmMission(id="session-a", owner_id="owner", auth_version=1, request_key="team", fingerprint="team",
                          source_turn_id="run-a", goal="test", connections="[]", grants_key="test")],
            [SwarmMember(session_id="session-a", mission_id="session-a", name="Leader", position=0, model="test")],
        )
        identity = SimpleNamespace(require_current=AsyncMock())
        service = ProductReadService(SimpleNamespace(database=self.database, product_identity=identity))
        reader = Reader(self.owner, ProductPrincipal(
            id="owner", kind="google", method="oidc", email="", name="Owner", role="member",
            enabled=True, authority_version="1",
        ))
        first = await service.listing(reader, target="automation_chats", query="50%_a", limit=1)
        self.assertEqual([row["id"] for row in first["sessions"]], ["first"])
        self.assertEqual(first["sources"], {"native": "available"})
        self.assertIsNone(first["search_limits"])
        self.assertTrue(first["has_more"])
        cursor = first["next_cursor"]
        second = await service.listing(reader, target="automation_chats", query="50%_a", limit=1, cursor=cursor)
        self.assertEqual([row["id"] for row in second["sessions"]], ["second"])
        self.assertFalse(second["has_more"])
        saved = await service.listing(reader, target="automation_chats", session_id="second")
        self.assertEqual([row["id"] for row in saved["sessions"]], ["second"])
        for key in ("private", "session-b", "session-a", "child-a", "delivery", "deleted", "archived", "slack"):
            page = await service.listing(reader, target="automation_chats", session_id=key)
            self.assertEqual(page["sessions"], [], key)
        with self.assertRaises(HTTPException) as invalid:
            await service.listing(reader, source="native", target="personal_root_titles", query="50%_a", cursor=cursor)
        self.assertEqual(invalid.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            await service.listing(reader, target="automation_chats", session_id="second", cursor=cursor)
        with self.assertRaises(HTTPException):
            await service.listing(reader, target="automation_chats", source="legacy")

        # A standalone schedule accepts an owned private web session, not just credential roots.
        private = await self.service.listing(Reader(self.owner), target="automation_chats")
        self.assertEqual([row["id"] for row in private["sessions"]], ["leaf", "private"])
        self.assertFalse(private["has_more"])
        self.assertEqual(private["ancestors"], [])

    async def test_navigation_uses_provenance_before_paging_and_preserves_direct_links(self):
        service = self.service
        reader = Reader(self.owner)
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session-a")).title = "Approved delivery"
            child = await db.get(Session, "child-a")
            child.title = "Acceptance review"
            child.updated_at = deadline(2)
            (await db.get(Session, "leaf")).title = "Renamed review"
        await self.seed(
            [Session(id="delivery", owner_id="owner", model="test", visibility="private",
                     title="Renamed delivery", updated_at=deadline(3))],
            [turn("delivery-turn", "delivery", "completed")],
            [
                Event(session_id="delivery", turn_id="delivery-turn", kind=CHILD,
                      identity="graph-terminal-delivery-child:delivery-turn", content="sealed"),
                Goal(session_id="child-a", owner_id="owner", source_turn_id="child-turn", auth_version=1,
                     objective="test", model="test", grants_key="test"),
                Message(session_id="leaf", turn_id="leaf-turn", role="assistant", identity="private-review",
                        content=self.security.seal("Only in the review message")),
            ],
            [AcceptanceSubmission(id="submission", session_id="child-a", turn_id="child-turn",
                                  input_id="input", generation=1, object_id="object")],
            [AcceptanceDispatch(submission_id="submission", reviewer_session_id="leaf", reviewer_turn_id="leaf-turn")],
        )
        page = await service.listing(reader, source="native", limit=1)
        self.assertEqual([row["id"] for row in page["sessions"]], ["child-a"])
        self.assertEqual([row["id"] for row in page["ancestors"]], ["session-a"])
        last = await service.listing(reader, source="native", limit=1, cursor=page["next_cursor"])
        self.assertEqual([row["id"] for row in last["sessions"]], ["session-a"])
        self.assertFalse(last["has_more"])
        self.assertEqual({row.id for row in await self.database.list_sessions(self.owner)}, {"session-a", "child-a"})
        for term, expected in (("review", ["child-a"]), ("delivery", ["session-a"]), ("Only in the review message", [])):
            hits = await service.listing(reader, source="native", query=term)
            self.assertEqual([row["id"] for row in hits["sessions"]], expected)
        for key in ("delivery", "leaf"):
            self.assertEqual((await service.detail(reader, key, "native"))["session"]["id"], key)
            with self.assertRaises(HTTPException) as denied:
                await service.detail(Reader(self.other), key, "native")
            self.assertEqual(denied.exception.status_code, 404)

    async def test_expired_machine_parent_is_omitted_without_dropping_the_page(self):
        await self.seed([
            Session(id="other-chat", owner_id="owner", model="test", visibility="private", updated_at=deadline(2)),
            ProductTurnAuthority(turn_id="child-turn", actor_id="owner", authority_version="a" * 64, deadline=deadline(-1)),
        ])
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "child-a")).updated_at = deadline(-2)
        principal = SimpleNamespace(machine=True, individual=False, grant=object())
        self.owner.product_principal = principal
        reader = Reader(self.owner, principal)
        identity = SimpleNamespace(require_current=AsyncMock())
        service = ProductReadService(SimpleNamespace(database=self.database, product_identity=identity))
        page = await service.listing(reader, source="native", limit=2)
        self.assertEqual([row["id"] for row in page["sessions"]], ["other-chat", "leaf"])
        self.assertNotIn("child-a", [row["id"] for row in page["ancestors"]])
        with self.assertRaises(HTTPException) as denied:
            await service.detail(reader, "child-a", "native")
        self.assertEqual(denied.exception.status_code, 403)
        # The deadline may pass after the first check but before the metadata read.
        with patch.object(service, "machine_readable", AsyncMock(return_value={"child-a"})):
            with self.assertRaises(HTTPException) as expired:
                await service.detail(reader, "child-a", "native")
            self.assertEqual(expired.exception.status_code, 403)
        identity.require_current.side_effect = HTTPException(403, "Access changed.")
        with self.assertRaises(HTTPException) as revoked:
            await service.listing(reader, source="native", limit=2)
        self.assertEqual(revoked.exception.status_code, 403)


class RunReadTests(RunFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.database.sessions.begin() as db:
            db.add_all([
                Artifact(
                    id="artifact-a", session_id="session-a", turn_id="run-a",
                    name="report.txt", media_type="text/plain", digest="d" * 64,
                    content_hash="e" * 64, size=12,
                ),
                Artifact(
                    id="artifact-b", session_id="session-a", turn_id="run-b",
                    name="neighbour.txt", media_type="text/plain", digest="f" * 64,
                    content_hash="1" * 64, size=12,
                ),
                Event(
                    session_id="session-a", turn_id="run-a", kind="worker",
                    identity="event-a", content="{}",
                ),
                Event(
                    session_id="session-a", turn_id="run-b", kind="worker",
                    identity="event-b", content="{}",
                ),
            ])

    async def test_artifacts_are_limited_to_the_run_lineage(self):
        response = await self.request(self.owner, "GET", "/api/product/runs/run-a/artifacts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.json()["artifacts"]], ["artifact-a"],
        )

    async def test_events_are_bounded_and_ordered(self):
        response = await self.request(self.owner, "GET", "/api/product/runs/run-a/events")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([item["kind"] for item in payload["events"]], ["worker"])
        self.assertFalse(payload["has_more"])
        self.assertIsNone(payload["next_after"])

    async def test_another_person_cannot_read_private_run_outputs(self):
        for path in ("artifacts", "events"):
            response = await self.request(
                self.other, "GET", f"/api/product/runs/run-a/{path}",
            )
            self.assertEqual(response.status_code, 404)


class RunResumeTests(RunFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.seed(
            [Session(
                id="resume-session", owner_id="owner", model="test",
                visibility="private", status="waiting", active_turn="waiting",
            )],
            [
                turn("run-resume", "resume-session", "running"),
                turn("waiting", "resume-session", "waiting"),
                turn("resumed", "resume-session", "queued"),
                turn("foreign", "resume-session", "queued"),
            ],
            [
                admission("run-resume", "run-resume"),
                admission("waiting", "run-resume"),
                admission("resumed", "run-resume"),
                admission("foreign", "foreign"),
            ],
        )
        async with self.database.sessions.begin() as db:
            row = await db.get(Turn, "waiting")
            row.preparation = self.security.seal("{}")
        self.resumed = Turn(
            id="resumed", session_id="resume-session", actor_id="owner",
            request_key="api-resume:answer", request_fingerprint="f", prompt="",
            model="test", status="queued", workflow_id="workflow-resumed",
            created_at=deadline(),
        )

    async def test_resume_reuses_the_admitted_revision(self):
        with patch.object(self.database, "resume", AsyncMock(return_value=self.resumed)) as resume:
            response = await self.request(
                self.owner, "POST", "/api/product/runs/run-resume/resume",
                json={"request_key": "answer", "results": {}},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["run_id"], "run-resume")
        self.assertEqual(response.json()["turn_id"], "resumed")
        self.assertEqual(response.json()["graph"], {"id": "graph", "revision": 3})
        self.assertEqual(resume.await_args.args[3], "api-resume:answer")

    async def test_resume_refuses_a_rebinding_to_another_root(self):
        foreign = Turn(
            id="foreign", session_id="resume-session", actor_id="owner",
            request_key="api-resume:answer", request_fingerprint="f", prompt="",
            model="test", status="queued", workflow_id="workflow-foreign",
            created_at=deadline(),
        )
        with patch.object(self.database, "resume", AsyncMock(return_value=foreign)):
            response = await self.request(
                self.owner, "POST", "/api/product/runs/run-resume/resume",
                json={"request_key": "answer", "results": {}},
            )
        self.assertEqual(response.status_code, 409)

    async def test_resume_refuses_an_oversized_checkpoint_payload(self):
        response = await self.request(
            self.owner, "POST", "/api/product/runs/run-resume/resume",
            json={"request_key": "answer", "results": {"x": "a" * 300_000}},
        )
        self.assertEqual(response.status_code, 413)

    async def test_resume_of_a_non_waiting_run_is_a_conflict(self):
        with patch.object(self.database, "resume", AsyncMock(return_value=self.resumed)):
            response = await self.request(
                self.owner, "POST", "/api/product/runs/run-a/resume",
                json={"request_key": "answer", "results": {}},
            )
        self.assertEqual(response.status_code, 409)


class RunAdmissionTests(RunFixture):
    async def test_missing_or_blank_prompt_is_rejected_before_submit(self):
        body = {
            "session_id": "session-a", "request_key": "empty",
            "graph": {"id": "graph", "revision": 3}, "parameters": {"count": 0},
        }
        with patch.object(self.database, "submit", new_callable=AsyncMock) as submit:
            for fields in ({}, {"prompt": ""}, {"prompt": " \t\n\u00a0"}, {"prompt": "\x1c"}):
                with self.subTest(fields=fields):
                    response = await self.request(
                        self.owner, "POST", "/api/product/runs", json={**body, **fields},
                    )
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["detail"][0]["loc"], ["body", "prompt"])
            submit.assert_not_called()

    async def test_admission_uses_the_api_operation_key(self):
        created = Turn(
            id="api-run", session_id="session-a", actor_id="owner",
            request_key="api:request-1", request_fingerprint="f", prompt="hello",
            model="test", status="queued", workflow_id="workflow-api-run",
        )
        async with self.database.sessions.begin() as db:
            db.add(created)
        submit = AsyncMock(return_value=created)
        with patch.object(self.database, "submit", submit):
            response = await self.request(
                self.owner, "POST", "/api/product/runs",
                json={
                    "session_id": "session-a", "request_key": "request-1",
                    "prompt": "  hello\n", "graph": {"id": "graph", "revision": 3},
                    "parameters": {"count": 0},
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["run_id"], "api-run")
        message = submit.await_args.args[2]
        self.assertEqual(message.prompt, "  hello\n")
        self.assertEqual(message.parameters, {"count": 0})
        self.assertEqual(message.request_key, "api:request-1")
        self.assertEqual(message.mode, "when_idle")
        self.assertEqual(message.graph, GraphReference(id="graph", revision=3))

    async def test_repeated_api_request_returns_the_same_run(self):
        message = NewMessage(
            prompt="same", request_key="api:same", graph=GraphReference(id="graph", revision=3),
        )
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="existing", session_id="session-a", actor_id="owner",
                request_key="api:same", request_fingerprint=message.request_fingerprint(entry_source="api"),
                prompt="fixture", model="test", status="queued",
                workflow_id="workflow-existing",
            ))
        repeated = await self.database.submit(self.owner, "session-a", message, entry_source="api")
        self.assertEqual(repeated.id, "existing")
        with self.assertRaises(HTTPException) as error:
            await self.database.submit(
                self.owner, "session-a", message.model_copy(update={"prompt": "different"}), entry_source="api",
            )
        self.assertEqual(error.exception.status_code, 409)
        async with self.database.sessions() as db:
            count = await db.scalar(
                select(func.count()).select_from(Turn).where(Turn.request_key == "api:same")
            )
        self.assertEqual(count, 1)
