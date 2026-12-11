"""Run-scoped admission, cancellation and reads over native turns.

The root lineage is the admitted graph root plus steering inputs and delegated
child sessions. A neighbouring root in the same conversation must keep its own
state, and another person's private run must not be readable.
"""

import asyncio
import copy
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
from sqlalchemy import func, select, text
from test_graph_historical_integrity import OLD_GRAPH, historical_digest

from taskonaut.agent_graph_api import routes as graph_routes
from taskonaut.agent_graph_contracts import GraphReference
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
from taskonaut.models import Artifact, Base, Effect, Event, Session, Turn, User
from taskonaut.product_runs import routes
from taskonaut.security import Security
from taskonaut.settings import Settings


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
            await self.database.graphs.retire("graph")
        self.assertEqual(active.exception.status_code, 409)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "resume")).status = "stopped"
        await self.database.stopped("resume")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run-a")).state, "stopped")
        await self.database.graphs.retire("graph")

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
            await self.database.graphs.retire("graph")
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
            await self.database.graphs.retire("graph")
        self.assertEqual(active.exception.status_code, 409)
        await self.database.fail("run-b", "Synthetic settled failure", only_unsettled=True)
        await self.database.graphs.retire("graph")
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
                    "prompt": "hello", "graph": {"id": "graph", "revision": 3},
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["run_id"], "api-run")
        message = submit.await_args.args[2]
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
