"""Graph waits retain their original clocks and reject stale authority."""

import asyncio
import json
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_gitlab_account_authority
from cryptography.fernet import Fernet
from fastapi import HTTPException
from graph_wait_probe import GraphWaitActivityProtocolWorkflow
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    InputBinding,
    NodeLimits,
    NodeResult,
    PredicateWait,
    QuestionWait,
    TimerWait,
    WaitNode,
)
from taskonaut.agent_graph_instance import LaunchInputs, record_inputs
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import GRAPH_WEBHOOK_INPUT, AgentGraphs
from taskonaut.agent_graph_wait import GraphWaits
from taskonaut.contracts import Grant, GuidanceChanged, PreparedTurn, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.models import Artifact, Event, Session, Turn, User
from taskonaut.security import Security


class WaitStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (User.__table__, Session.__table__, Turn.__table__, Event.__table__, AgentGraphAdmission.__table__,
                          AgentGraphRun.__table__, AgentGraphVisit.__table__, AgentGraphReservation.__table__,
                          AgentGraphAuthority.__table__):
                await connection.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())
        self.allowed = True
        self.guidance: str | None = None

        async def authorize(scope, *, input_id=None, db=None, settled_receipt=False):
            if not self.allowed:
                raise PermissionError("Revoked.")
            if self.guidance is not None and input_id is not None and input_id != self.guidance:
                raise GuidanceChanged("New guidance superseded the input.")
            return []

        async def authorize_scope_result(scope, *, input_id=None, db=None, settled_receipt=False):
            if not self.allowed:
                raise PermissionError("Revoked.")
            return [], None, None

        async def check_guidance(db, turn_id, input_id):
            if self.guidance is not None and input_id != self.guidance:
                raise GuidanceChanged("New guidance superseded the input.")

        async def frontier(db, turn_id):
            return self.guidance or "input"

        async def product_turn(db, turn, grant):
            return None

        async def scope_grants(db, scope, session):
            return scope.grants

        database = SimpleNamespace(sessions=self.sessions, security=self.security, authorize_scope=authorize,
                                   _authorize_scope=authorize_scope_result,
                                   _check_input_guidance=check_guidance,
                                   goals=SimpleNamespace(acceptance_input_frontier=frontier),
                                   _check_product_turn=product_turn, scope_grants=scope_grants)
        self.graphs = AgentGraphs(database)
        database.graphs = self.graphs
        self.waits = GraphWaits(database)
        long_wait = self._testMethodName.startswith("test_read_long_wait_")
        timeout_seconds = 300 if long_wait else 30
        limit_seconds = 600 if long_wait else 60
        admission_seconds = 900 if long_wait else 120
        spec = (PredicateWait(operation="gitlab_projects", grant_id="grant", predicate='result["ready"] == True',
                               interval_seconds=5, max_attempts=2)
                 if self._testMethodName.startswith("test_read_") else TimerWait(duration_seconds=10))
        if self._testMethodName == "test_noninteractive_question_follows_unavailable_edge":
            spec = QuestionWait(question="Which project is in scope?")
        self.node = WaitNode(id="wait", label="Wait", outcomes=("satisfied", "timeout", "unavailable"),
                              wait=spec, timeout_seconds=timeout_seconds, reason="Waiting",
                              inputs={"search": InputBinding(kind="input", key="ticket")}
                              if self._testMethodName == "test_read_uses_admitted_webhook_arguments" else {},
                              limits=NodeLimits(deadline_seconds=limit_seconds))
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="wait", nodes=(self.node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="wait", on_outcome=outcome, target_node_id=None)
                        for outcome in self.node.outcomes))
        routes = self.graphs.route_pins(definition)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True))
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", surface="web",
                           status="running", active_turn="turn"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal(""), model="test", status="running",
                        workflow_id="workflow"))
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(seconds=admission_seconds)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="wait", visit=1, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="wait"))
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        self.scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test", graph=binding)
        if isinstance(spec, PredicateWait):
            self.scope.grants = [Grant(id="grant", kind="gitlab", revision=1, credential="unused")]

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_noninteractive_question_follows_unavailable_edge(self):
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, self.scope.turn_id)
            record_inputs(self.waits.database, db, turn, LaunchInputs(parameters={"interactive": False}),
                          start_instance=False)
        decision = await self.waits.advance(self.scope, "input")
        self.assertEqual(decision.kind, "complete")
        self.assertEqual(decision.result.outcome, "unavailable")
        recovered = await self.waits.advance(self.scope, "input", recover=True)
        self.assertEqual(recovered, decision)

    async def test_dispatch_identity_cannot_be_reused_by_another_visit(self):
        async with self.sessions.begin() as db:
            await self.graphs.reserve(db, self.scope, "tool", "logical-operation")
        async with self.sessions.begin() as db:
            run = await db.get(AgentGraphRun, "turn")
            run.visit = 2
            db.add(AgentGraphVisit(turn_id="turn", ordinal=2, node_id="wait"))
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        later = replace(self.scope, graph=binding)
        async with self.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.reserve(db, later, "tool", "logical-operation")

    async def test_timer_reuses_state_and_rejects_revoked_scope(self):
        first = await self.waits.advance(self.scope, "input")
        second = await GraphWaits(self.waits.database).advance(self.scope, "input")
        self.assertEqual(first.kind, "sleep")
        self.assertEqual(first.progress, second.progress)
        self.assertEqual(first.wake_at, second.wake_at)
        self.allowed = False
        with self.assertRaises(PermissionError):
            await self.waits.advance(self.scope, "input")

    async def test_retained_timer_settles_after_new_guidance_without_changing_its_binding(self):
        first = await self.waits.advance(self.scope, "input")
        self.guidance = "new-input"
        recovered = await self.waits.advance(self.scope, "input", recover=True)
        self.assertEqual(recovered, first)
        with self.assertRaisesRegex(PermissionError, "retained graph wait is invalid"):
            await self.waits.advance(self.scope, self.guidance)
        with patch("taskonaut.agent_graph_wait.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(first.progress.ready_at) + timedelta(milliseconds=1)
            result = await self.waits.advance(self.scope, "input")
        self.assertEqual(result.result.outcome, "satisfied")
        self.assertEqual(result.progress.started_at, first.progress.started_at)
        self.assertEqual(result.progress.ready_at, first.progress.ready_at)
        self.assertEqual(await self.waits.advance(self.scope, "input", recover=True), result)
        self.allowed = False
        with self.assertRaisesRegex(PermissionError, "Revoked"):
            await self.waits.advance(self.scope, "input")
        self.allowed = True
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="object"))
        self.assertTrue(await self.graphs.complete(self.scope, result.result, conversation, objects))
        self.assertTrue(await self.graphs.complete(self.scope, result.result, conversation, objects))
        objects.put.assert_awaited_once()

    async def test_unstarted_timer_rejects_superseded_input(self):
        self.guidance = "new-input"
        with self.assertRaises(GuidanceChanged):
            await self.waits.advance(self.scope, "input")
        async with self.sessions() as db:
            self.assertIsNone(await self.waits.progress(db, self.scope.graph))
        self.assertEqual((await self.waits.advance(self.scope, self.guidance)).kind, "sleep")

    async def test_timer_reaches_its_original_ready_time(self):
        first = await self.waits.advance(self.scope, "input")
        async with self.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["ready_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        result = await self.waits.advance(self.scope, "input")
        again = await self.waits.advance(self.scope, "input")
        self.assertEqual(result.kind, "complete")
        self.assertEqual(result.result.outcome, "satisfied")
        self.assertEqual(result, again)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="object"))
        async with self.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(auth_version=2))
        with self.assertRaises(PermissionError):
            await self.graphs.complete(self.scope, result.result, conversation, objects)
        async with self.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(auth_version=1))
        with self.assertRaises(PermissionError):
            await self.graphs.complete(self.scope, NodeResult(outcome="timeout", summary="Wait timeout."),
                                       conversation, objects)
        self.assertTrue(await self.graphs.complete(self.scope, result.result, conversation, objects))
        self.assertTrue(await self.graphs.complete(self.scope, result.result, conversation, objects))
        self.assertEqual(objects.put.await_count, 1)

    async def test_authored_expiry_and_step_projection(self):
        first = await self.waits.advance(self.scope, "input")
        async with self.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        result = await self.waits.advance(self.scope, "input")
        self.assertEqual(result.result.outcome, "timeout")
        async with self.sessions() as db:
            projected = await self.waits.progress(db, self.scope.graph)
        self.assertEqual(projected, result.progress)

    async def test_hard_deadline_does_not_follow_timeout_edge(self):
        await self.waits.advance(self.scope, "input")
        with patch("taskonaut.agent_graph_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(seconds=121)
            with self.assertRaises(PermissionError):
                await self.waits.advance(self.scope, "input")

    async def test_wait_clamps_before_goal_deadline(self):
        def contract(deadline):
            return GoalContractSnapshot(generation=1, session_id="session", objective="goal",
                terms=EngineeringGoalTerms(version=1, allowed_targets=(), allowed_effects=(), deadline=deadline,
                                           acceptance_phase="source"))

        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        goal_deadline = datetime.now(UTC) + timedelta(seconds=10)
        short = replace(self.scope, goal_contract=contract(goal_deadline))
        with patch("taskonaut.runtime.current", return_value=runtime):
            result = await self.waits.advance(short, "input")
        self.assertLess(datetime.fromisoformat(result.progress.deadline), goal_deadline)
        self.assertGreater(datetime.fromisoformat(result.progress.deadline), datetime.now(UTC))

    async def test_read_false_then_true_and_no_early_check(self):
        tool = AsyncMock(side_effect=[{"ready": False}, {"ready": True}])
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input")
            early = await self.waits.advance(self.scope, "input")
            self.assertEqual(first.kind, "sleep")
            self.assertEqual(early.progress.attempts, 1)
            self.assertEqual(tool.await_count, 1)
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["progress"]["next_check_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                event.content = self.security.seal(state)
            result = await self.waits.advance(self.scope, "input")
            self.assertEqual(result.result.outcome, "satisfied")
            self.assertEqual(result.progress.attempts, 2)
            self.assertEqual(tool.await_count, 2)
            self.assertEqual((await self.waits.advance(self.scope, "input")).result, result.result)

    async def test_read_missing_result_is_unavailable(self):
        tool = AsyncMock(return_value={})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            result = await self.waits.advance(self.scope, "input")
        self.assertEqual(result.result.outcome, "unavailable")
        self.assertEqual(tool.await_count, 1)

    async def test_read_wait_remains_fenced_after_new_guidance(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input")
            self.assertEqual(first.kind, "sleep")
            self.guidance = "new-input"
            for recover in (False, True):
                with self.assertRaises(GuidanceChanged):
                    await self.waits.advance(self.scope, "input", recover=recover)
        tool.assert_awaited_once()

    async def test_read_uses_admitted_webhook_arguments(self):
        async with self.sessions.begin() as db:
            db.add(Event(
                session_id="session", turn_id="turn", kind=GRAPH_WEBHOOK_INPUT,
                identity=f"{GRAPH_WEBHOOK_INPUT}:turn", content=self.security.seal({"ticket": "fixture"}),
            ))
        tool = AsyncMock(return_value={"ready": True})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            decision = await self.waits.advance(self.scope, "input")
        self.assertEqual(decision.result.outcome, "satisfied")
        tool.assert_awaited_once()
        self.assertEqual(tool.await_args.args[3], {"search": "fixture"})

    async def test_read_attempt_cap(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input")
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["progress"]["next_check_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                event.content = self.security.seal(state)
            result = await self.waits.advance(self.scope, "input")
            self.assertEqual(result.result.outcome, "timeout")
            self.assertEqual(result.progress.attempts, 2)
            await self.waits.advance(self.scope, "input")
            self.assertEqual(tool.await_count, 2)

    async def test_read_recovery_never_dispatches_or_repeats_uncertain_check(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            with self.assertRaises(PermissionError):
                await self.waits.advance(self.scope, "input", recover=True)
            first = await self.waits.advance(self.scope, "input")
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["pending"] = {"call_id": "wait_1_1"}
                event.content = self.security.seal(state)
            recovered = await self.waits.advance(self.scope, "input", recover=True)
            repeated = await self.waits.advance(self.scope, "input", recover=True)
        self.assertEqual(recovered.result.outcome, "unavailable")
        self.assertEqual(recovered, repeated)
        self.assertEqual(tool.await_count, 1)

    async def test_read_recovery_expired_pending_settles_timeout_without_io(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input")
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["pending"] = {"call_id": "wait_1_1"}
                state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                event.content = self.security.seal(state)
            recovered = await self.waits.advance(self.scope, "input", recover=True)
            repeated = await self.waits.advance(self.scope, "input", recover=True)
        self.assertEqual(recovered.result.outcome, "timeout")
        self.assertEqual(recovered, repeated)
        self.assertEqual(tool.await_count, 1)

    async def test_read_recovery_uses_the_supplied_exhausted_deadline_for_pending(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        expired = datetime.now(UTC) - timedelta(seconds=1)
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input")
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["pending"] = {"call_id": "wait_1_1"}
                event.content = self.security.seal(state)
            recovered = await self.waits.advance(
                self.scope, "input", recover=True, deadline=expired.isoformat(),
            )
        self.assertEqual(recovered.result.outcome, "timeout")
        self.assertEqual(recovered.progress.deadline, expired.isoformat())
        self.assertEqual(tool.await_count, 1)

    async def test_read_uses_supplied_deadline_and_never_extends_it(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        current = datetime.now(UTC)
        first_deadline = current + timedelta(seconds=25)
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await self.waits.advance(self.scope, "input", deadline=first_deadline.isoformat())
            self.assertEqual(first.progress.deadline, first_deadline.isoformat())
            async with self.sessions.begin() as db:
                event = await db.scalar(select(Event).where(Event.identity == first.wait_id))
                state = json.loads(self.security.unseal(event.content))
                state["progress"]["next_check_at"] = (current + timedelta(seconds=300)).isoformat()
                event.content = self.security.seal(state)
            later = await self.waits.advance(
                self.scope, "input", deadline=(current + timedelta(seconds=50)).isoformat(),
            )
            self.assertEqual(later.progress.deadline, first_deadline.isoformat())
            earlier = current + timedelta(seconds=10)
            narrowed = await self.waits.advance(self.scope, "input", deadline=earlier.isoformat())
            self.assertEqual(narrowed.progress.deadline, earlier.isoformat())
            self.assertEqual(narrowed.wake_at, earlier.isoformat())
            async with self.sessions() as db:
                persisted = await self.waits.progress(db, self.scope.graph)
            self.assertEqual(persisted.deadline, earlier.isoformat())
        self.assertEqual(tool.await_count, 1)

    async def test_read_clamps_absolute_deadline_to_hard_graph_deadline(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        requested = datetime.now(UTC) + timedelta(seconds=500)
        with patch("taskonaut.runtime.current", return_value=runtime):
            result = await self.waits.advance(
                self.scope, "input", deadline=requested.isoformat(),
            )
        self.assertEqual(result.kind, "sleep")
        self.assertEqual(tool.await_count, 1)
        self.assertLess(datetime.fromisoformat(result.progress.deadline), requested)
        self.assertGreater(datetime.fromisoformat(result.progress.deadline), datetime.now(UTC))
        async with self.sessions() as db:
            persisted = await self.waits.progress(db, self.scope.graph)
        self.assertEqual(persisted.deadline, result.progress.deadline)

    async def test_read_recovery_without_receipt_settles_expired_deadline_as_timeout(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        expired = datetime.now(UTC) - timedelta(seconds=1)
        with patch("taskonaut.runtime.current", return_value=runtime):
            self.allowed = False
            with self.assertRaises(PermissionError):
                await self.waits.advance(
                    self.scope, "input", recover=True, deadline=expired.isoformat(),
                )
            async with self.sessions() as db:
                self.assertIsNone(await self.waits.progress(db, self.scope.graph))
            self.allowed = True
            result = await self.waits.advance(
                self.scope, "input", recover=True, deadline=expired.isoformat(),
            )
            repeated = await self.waits.advance(
                self.scope, "input", recover=True, deadline=expired.isoformat(),
            )
            async with self.sessions() as db:
                progress = await self.waits.progress(db, self.scope.graph)
        self.assertEqual(result.kind, "complete")
        self.assertEqual(result.result.outcome, "timeout")
        self.assertEqual(repeated, result)
        self.assertEqual(progress.state, "timeout")
        self.assertEqual(progress.deadline, expired.isoformat())
        self.assertEqual(tool.await_count, 0)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="object"))
        self.assertTrue(await self.graphs.complete(self.scope, result.result, conversation, objects))

    async def test_read_recovery_without_receipt_refuses_unexpired_deadline(self):
        tool = AsyncMock(return_value={"ready": False})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        future = datetime.now(UTC) + timedelta(seconds=60)
        with (
            patch("taskonaut.runtime.current", return_value=runtime),
            self.assertRaisesRegex(PermissionError, "no retained receipt"),
        ):
            await self.waits.advance(
                self.scope, "input", recover=True, deadline=future.isoformat(),
            )
        self.assertEqual(tool.await_count, 0)
        async with self.sessions() as db:
            self.assertIsNone(await self.waits.progress(db, self.scope.graph))

    async def test_read_long_wait_workflow_uses_one_deadline_and_pending_expiry_is_timeout(self):
        from temporalio.exceptions import ActivityError

        from taskonaut.workflow import CONTROL, TurnWorkflow

        start = datetime.now(UTC)
        offset = [0.0]

        def clock_now():
            return start + timedelta(seconds=offset[0])

        async def interrupted_read(*args, **kwargs):
            offset[0] = 300
            raise asyncio.CancelledError()

        tool = AsyncMock(side_effect=interrupted_read)
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        failure = ActivityError(
            "Activity timed out at the wait deadline", scheduled_event_id=1, started_event_id=2,
            identity="worker-a", activity_type="taskonaut_advance_graph_wait_deadline_v1",
            activity_id="wait", retry_state=None,
        )
        calls = []

        async def execute(name, *, args, result_type, **options):
            calls.append((name, args, options))
            if name == "taskonaut_advance_graph_wait_deadline_v1":
                try:
                    return await self.waits.advance(args[0], args[1], deadline=args[2])
                except asyncio.CancelledError:
                    raise failure
            if name == "taskonaut_recover_graph_wait_deadline_v1":
                return await self.waits.advance(args[0], args[1], recover=True, deadline=args[2])
            raise AssertionError(f"Unexpected activity: {name}")

        self.guidance = "turn"
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        prepared = PreparedTurn(scope=self.scope, prompt="", graph_node=self.node)
        deadline = start + timedelta(seconds=300)
        with (
            patch("taskonaut.runtime.current", return_value=runtime),
            patch("taskonaut.agent_graph_wait.datetime", wraps=datetime) as wait_clock,
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.patched", return_value=True),
            patch("taskonaut.workflow.workflow.now", side_effect=clock_now),
        ):
            wait_clock.now.side_effect = lambda tz=None: clock_now()
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))

        self.assertEqual(output.outcome, "timeout")
        self.assertEqual([name for name, _, _ in calls], [
            "taskonaut_advance_graph_wait_deadline_v1",
            "taskonaut_recover_graph_wait_deadline_v1",
        ])
        _advance_name, advance_args, advance_options = calls[0]
        self.assertEqual(advance_args, [self.scope, "turn", deadline.isoformat()])
        self.assertEqual(advance_options["start_to_close_timeout"], timedelta(seconds=300))
        self.assertEqual(advance_options["schedule_to_close_timeout"], timedelta(seconds=300))
        self.assertEqual(advance_options["retry_policy"].maximum_attempts, 1)
        _recover_name, recover_args, recover_options = calls[1]
        self.assertEqual(recover_args, [self.scope, "turn", deadline.isoformat()])
        self.assertEqual(recover_options["start_to_close_timeout"], CONTROL["start_to_close_timeout"])
        self.assertEqual(recover_options["schedule_to_close_timeout"], CONTROL["schedule_to_close_timeout"])
        self.assertEqual(tool.await_count, 1)
        async with self.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertEqual(progress.state, "timeout")

    async def test_read_long_wait_workflow_first_activity_expiry_settles_timeout(self):
        from temporalio.exceptions import ActivityError

        from taskonaut.workflow import TurnWorkflow

        start = datetime.now(UTC)
        offset = [0.0]

        def clock_now():
            return start + timedelta(seconds=offset[0])

        tool = AsyncMock(return_value={"ready": True})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)))
        failure = ActivityError(
            "First activity expired in queue", scheduled_event_id=1, started_event_id=2,
            identity="worker-a", activity_type="taskonaut_advance_graph_wait_deadline_v1",
            activity_id="wait", retry_state=None,
        )
        calls = []

        async def execute(name, *, args, result_type, **options):
            calls.append((name, args, options))
            if name == "taskonaut_advance_graph_wait_deadline_v1":
                offset[0] = 300
                raise failure
            if name == "taskonaut_recover_graph_wait_deadline_v1":
                return await self.waits.advance(args[0], args[1], recover=True, deadline=args[2])
            raise AssertionError(f"Unexpected activity: {name}")

        self.guidance = "turn"
        instance = object.__new__(TurnWorkflow)
        instance.graph_wait_id, instance.graph_wait_notice = None, 0
        prepared = PreparedTurn(scope=self.scope, prompt="", graph_node=self.node)
        deadline = start + timedelta(seconds=300)
        with (
            patch("taskonaut.runtime.current", return_value=runtime),
            patch("taskonaut.agent_graph_wait.datetime", wraps=datetime) as wait_clock,
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.patched", return_value=True),
            patch("taskonaut.workflow.workflow.now", side_effect=clock_now),
        ):
            wait_clock.now.side_effect = lambda tz=None: clock_now()
            output, _ = await instance.drive_graph_wait(prepared, Conversation(conversation_id="turn"))

        self.assertEqual(output.outcome, "timeout")
        self.assertEqual([name for name, _, _ in calls], [
            "taskonaut_advance_graph_wait_deadline_v1",
            "taskonaut_recover_graph_wait_deadline_v1",
        ])
        self.assertEqual(calls[1][1], [self.scope, "turn", deadline.isoformat()])
        self.assertEqual(tool.await_count, 0)
        async with self.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertEqual(progress.state, "timeout")

    async def test_read_activity_protocol_roundtrips_through_temporal_worker(self):
        from temporalio.contrib.pydantic import pydantic_data_converter
        from temporalio.worker import Worker
        from test_connector_sandbox import _start_time_skipping

        from taskonaut import runtime as runtime_module
        from taskonaut.agent_graph_runtime import (
            advance_graph_wait,
            advance_graph_wait_deadline,
            recover_graph_wait,
            recover_graph_wait_deadline,
        )

        tool = AsyncMock(return_value={"ready": True})
        probe = SimpleNamespace(
            database=self.waits.database,
            product_connections=SimpleNamespace(execution=SimpleNamespace(tool=tool)),
        )
        deadline = (datetime.now(UTC) + timedelta(seconds=25)).isoformat()
        with patch.object(runtime_module, "_runtime", probe):
            async with await _start_time_skipping(
                data_converter=pydantic_data_converter,
            ) as env:
                queue = f"graph-wait-protocol-{uuid.uuid4()}"
                async with Worker(
                    env.client, task_queue=queue,
                    workflows=[GraphWaitActivityProtocolWorkflow],
                    activities=[
                        advance_graph_wait, advance_graph_wait_deadline,
                        recover_graph_wait, recover_graph_wait_deadline,
                    ],
                ):
                    outcomes = await env.client.execute_workflow(
                        GraphWaitActivityProtocolWorkflow.run, args=[self.scope, deadline],
                        id=queue, task_queue=queue, execution_timeout=timedelta(seconds=10),
                    )
        self.assertEqual(outcomes, ["satisfied", "satisfied", "satisfied", "satisfied"])
        self.assertEqual(tool.await_count, 1)

    def test_timeout_and_outcome_validation(self):
        with self.assertRaises(ValidationError):
            self.node.model_copy(update={"timeout_seconds": True}).model_validate(
                {**self.node.model_dump(), "timeout_seconds": True}
            )
        with self.assertRaises(ValidationError):
            WaitNode(id="wait", label="Wait", outcomes=("satisfied", "timeout"), wait=TimerWait(duration_seconds=1),
                     timeout_seconds=5, reason="Waiting")
        self.assertEqual(len(QuestionWait(question="x" * 500).question), 500)
        with self.assertRaises(ValidationError):
            QuestionWait(question="x" * 501)


class WaitConnectorAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        node = WaitNode(id="fetch", label="Wait for account", outcomes=("satisfied", "timeout", "unavailable"),
                        wait=PredicateWait(operation="gitlab_projects", grant_id=self.grant.id,
                                           predicate='len(result["projects"]) > 0', interval_seconds=1,
                                           max_attempts=2),
                        inputs={}, timeout_seconds=30, reason="Account readiness",
                        limits=NodeLimits(deadline_seconds=60))
        if self._testMethodName.startswith("test_begin_"):
            successor_node = node.model_copy(update={"id": "successor"})
            nodes = (node, successor_node)
            edges = tuple(AgentEdge(id=outcome, source_node_id="fetch", on_outcome=outcome,
                                    target_node_id="successor" if outcome == "satisfied" else None)
                          for outcome in node.outcomes) + tuple(
                AgentEdge(id=f"next-{outcome}", source_node_id="successor", on_outcome=outcome, target_node_id=None)
                for outcome in node.outcomes)
        else:
            nodes = (node,)
            edges = tuple(AgentEdge(id=outcome, source_node_id="fetch", on_outcome=outcome, target_node_id=None)
                          for outcome in node.outcomes)
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="fetch", nodes=nodes, edges=edges)
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("fixture")
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(seconds=120)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch"))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)
        self.waits = GraphWaits(self.database)
        self.runtime_patch = patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service))
        self.runtime_patch.start()
        self.addCleanup(self.runtime_patch.stop)

    async def test_real_canonical_read_retains_wait_identity(self):
        capture = AsyncMock()
        self.service.source_captures = capture
        result = await self.waits.advance(self.scope, "turn")
        self.assertEqual(result.result.outcome, "satisfied")
        self.assertEqual(result.result.data["result"]["projects"][0]["id"], 42)
        binding = capture.retain.await_args.args[0]
        self.assertEqual((binding.run_id, binding.call_id, binding.input_id), (self.scope.root_run_id, "wait_1_1", "turn"))
        self.assertEqual(len(self.calls), 1)

    async def test_sibling_account_changes_do_not_move_pending_wait(self):
        from connection_instances import catalog_grants, connect, revoke

        connectors = self.service.connectors
        sibling = connectors.create_instance("gitlab", "Sibling")["instance_id"]
        connect(self.store, self.service.security, sibling,
                {**self.saved, "token": "synthetic-sibling-token"}, "Sibling")
        self.assertTrue(await catalog_grants(self.service, "actor", sibling))
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [self.grant])
        connectors.rename_instance(sibling, "Renamed sibling")
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [self.grant])
        revoke(self.store, sibling)
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [self.grant])
        result = await self.waits.advance(self.scope, "turn")
        self.assertEqual(result.result.outcome, "satisfied")
        self.assertEqual(len(self.calls), 1)

    async def test_selected_account_replacement_denies_pending_wait_before_transport(self):
        from connection_instances import catalog_grants, connect

        connectors = self.service.connectors
        sibling = connectors.create_instance("gitlab", "Sibling")["instance_id"]
        connect(self.store, self.service.security, sibling,
                {**self.saved, "token": "synthetic-sibling-token"}, "Sibling")
        sibling_grants = await catalog_grants(self.service, "actor", sibling)
        self.assertTrue(sibling_grants)
        connect(self.store, self.service.security, self.gitlab, self.saved, "Selected")
        self.assertEqual(await catalog_grants(self.service, "actor", sibling), sibling_grants)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def test_selected_account_revocation_denies_pending_wait_before_transport(self):
        from connection_instances import catalog_grants, connect, revoke

        sibling = self.service.connectors.create_instance("gitlab", "Sibling")["instance_id"]
        connect(self.store, self.service.security, sibling,
                {**self.saved, "token": "synthetic-sibling-token"}, "Sibling")
        sibling_grants = await catalog_grants(self.service, "actor", sibling)
        self.assertTrue(sibling_grants)
        revoke(self.store, self.gitlab)
        self.assertEqual(await catalog_grants(self.service, "actor", sibling), sibling_grants)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def test_retained_wait_action_survives_reload_and_fences_identity(self):
        from taskonaut.artifacts import SOURCE_CAPTURE_PREFIX
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore
        from taskonaut.work_progress import WorkProgress

        self.database.settings.artifact_bucket = ""
        self.database.settings.artifact_endpoint = ""
        self.service.source_captures = SourceCaptures(
            self.database, ObjectStore(self.database.settings, self.database.security), self.service)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=self.scope, prompt="")))
            db.add(User(id="intruder", username="intruder", display_name="Intruder",
                        password="unused", role="member"))
            db.add(Turn(id="other-turn", session_id="session", actor_id="actor", model="test",
                        status="completed", request_key="other", request_fingerprint="other",
                        prompt=self.database.security.seal(""), workflow_id="other"))
        await self.waits.advance(self.scope, "turn")
        async with self.database.sessions() as db:
            capture = (await db.scalars(select(Artifact).where(
                Artifact.name.startswith(SOURCE_CAPTURE_PREFIX)))).one()
            turn = await db.get(Turn, "turn")
            reader = await db.get(User, "actor")
            intruder = await db.get(User, "intruder")
            other_turn = await db.get(Turn, "other-turn")
        calls = len(self.calls)

        async def empty_events(*, run_id):
            return []

        async def no_snapshot(*, run_id, include_interrupted=False):
            return None

        runtime = SimpleNamespace(database=self.database, security=self.database.security,
            settings=self.database.settings, product_connections=self.service,
            stores=SimpleNamespace(steps=SimpleNamespace(list_events=empty_events, latest_snapshot=no_snapshot)))
        progress = WorkProgress(runtime)
        from connection_instances import catalog_grants, connect, revoke

        connectors = self.service.connectors
        sibling = connectors.create_instance("gitlab", "Sibling")["instance_id"]
        connect(self.store, self.service.security, sibling,
                {**self.saved, "token": "synthetic-sibling-token"}, "Sibling")
        connectors.rename_instance(sibling, "Renamed sibling")
        revoke(self.store, sibling)
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [self.grant])
        result, session = await progress.action(turn, "wait_1_1", None, reader=reader, capture_id=capture.id)
        self.assertEqual(session, "session")
        self.assertEqual(result["id"], "wait_1_1")
        self.assertEqual(result["source_capture"]["id"], capture.id)
        self.assertEqual(json.loads(result["output"])["projects"][0]["id"], 42)
        self.assertNotIn(self.credential, result["output"])
        window, _ = await progress.action(turn, "wait_1_1", None, reader=reader, capture_id=capture.id,
                                           limit=10, revision=result["revision"])
        self.assertEqual(window["output_window"]["next_offset"], 10)
        with self.assertRaises(HTTPException) as error:
            await progress.action(turn, "wait_1_1", None, reader=reader, capture_id=capture.id,
                                  revision="0" * 64)
        self.assertEqual(error.exception.status_code, 409)
        for source, capture_id in ((turn, "00000000-0000-0000-0000-000000000000"),
                                   (other_turn, capture.id)):
            with self.assertRaises(HTTPException) as error:
                await progress.action(source, "wait_1_1", None, reader=reader, capture_id=capture_id)
            self.assertEqual(error.exception.status_code, 404)
        for action_id in ("wait_1_2", "wait_2_1", "wait_01_1", "wait_1_0", "wait_1_257", "wait_1_1_extra"):
            with self.subTest(action_id=action_id), self.assertRaises(HTTPException) as error:
                await progress.action(turn, action_id, None, reader=reader, capture_id=capture.id)
            self.assertEqual(error.exception.status_code, 404)
        captures = self.service.source_captures
        envelope = json.loads(await captures.objects.get(capture.digest))
        forged_name = SOURCE_CAPTURE_PREFIX + captures.action_key("turn", self.scope.root_run_id, "wait_1_2")
        forged_id = captures.artifact_id(forged_name, envelope["observation"])
        async with self.database.sessions.begin() as db:
            db.add(Artifact(id=forged_id, session_id=capture.session_id, turn_id=capture.turn_id,
                            name=forged_name, media_type=capture.media_type, digest=capture.digest,
                            content_hash=capture.content_hash, size=capture.size))
        with self.assertRaises(HTTPException) as error:
            await progress.action(turn, "wait_1_2", None, reader=reader, capture_id=forged_id)
        self.assertEqual(error.exception.status_code, 410)
        with self.assertRaises(HTTPException) as error:
            await progress.action(turn, "wait_1_1", None, reader=intruder, capture_id=capture.id)
        self.assertEqual(error.exception.status_code, 403)
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).auth_version += 1
        with self.assertRaises(HTTPException) as error:
            await progress.action(turn, "wait_1_1", None, reader=reader, capture_id=capture.id)
        self.assertEqual(error.exception.status_code, 403)
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).auth_version -= 1
        from connection_instances import connect

        connect(self.store, self.service.security, self.gitlab, self.saved, "Reconnected GitLab account")
        with self.assertRaises(HTTPException) as error:
            await progress.action(turn, "wait_1_1", None, reader=reader, capture_id=capture.id)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(len(self.calls), calls)

    async def test_begin_preserves_same_visit_answer_but_clears_it_for_successor(self):
        answer = {"calls": {"question": {"answer": "accepted"}}}
        prepared = PreparedTurn(scope=self.scope, prompt="original prompt", conversation="pending conversation",
                                deferred_results=answer)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.deferred_results = self.database.security.seal(answer)
        objects = SimpleNamespace(get=AsyncMock(), put=AsyncMock(return_value="prior-conversation"))
        with patch.object(self.database, "public_conversation", new=AsyncMock(return_value="fresh conversation")):
            same = await self.database.graphs.begin(prepared, objects)
            self.assertEqual((same.prompt, same.conversation, same.deferred_results),
                             ("original prompt", "pending conversation", answer))
            async with self.database.sessions() as db:
                turn = await db.get(Turn, "turn")
                self.assertIsNotNone(turn.deferred_results)
            wait = await self.waits.advance(self.scope, "turn")
            conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
            from taskonaut.workspace_recovery import locked_scope

            lock_order = []
            lock_run = self.database.graphs.lock_run

            async def session_fence(*args, **kwargs):
                lock_order.append("session")
                return await locked_scope(*args, **kwargs)

            async def graph_fence(*args, **kwargs):
                lock_order.append("graph")
                return await lock_run(*args, **kwargs)

            with (patch("taskonaut.workspace_recovery.locked_scope", side_effect=session_fence),
                  patch.object(self.database.graphs, "lock_run", side_effect=graph_fence)):
                self.assertFalse(await self.database.graphs.complete(self.scope, wait.result, conversation, objects))
            self.assertEqual(lock_order, ["session", "graph"])
            successor = await self.database.graphs.begin(prepared, objects)
        self.assertEqual(successor.scope.graph.visit, 2)
        self.assertEqual(successor.scope.graph.node_id, "successor")
        self.assertIsNone(successor.deferred_results)
        self.assertEqual(successor.conversation, "fresh conversation")
        self.assertIn("Wait satisfied.", successor.prompt)
        self.assertNotEqual(successor.prompt, prepared.prompt)
        async with self.database.sessions() as db:
            self.assertIsNone((await db.get(Turn, "turn")).deferred_results)

    async def test_begin_settlement_rejects_guidance_after_wait_decision(self):
        decision = await self.waits.advance(self.scope, "turn")
        self.assertEqual(decision.result.outcome, "satisfied")
        async with self.database.sessions.begin() as db:
            db.add(Turn(id="direction", session_id="session", actor_id="actor", parent_turn="turn",
                        model="test", status="accepted", request_key="direction", request_fingerprint="direction",
                        prompt=self.database.security.seal("new direction"), workflow_id="direction"))
            await db.flush()
            db.add(Event(session_id="session", turn_id="direction", kind="steering_admitted",
                         identity="steering:direction", content=self.database.security.seal({})))
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="prior-conversation"))
        with self.assertRaises(PermissionError):
            await self.database.graphs.complete(self.scope, decision.result, conversation, objects)
        objects.put.assert_not_awaited()
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            self.assertEqual((run.visit, run.node_id, run.state), (1, "fetch", "active"))
            self.assertIsNone(visit.output)
            self.assertIsNone(visit.output_digest)
            self.assertIsNone(await db.get(AgentGraphVisit, ("turn", 2)))

    async def test_begin_settlement_rejects_stop_after_wait_decision(self):
        decision = await self.waits.advance(self.scope, "turn")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.status = "stopped"
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="prior-conversation"))
        with self.assertRaises(PermissionError):
            await self.database.graphs.complete(self.scope, decision.result, conversation, objects)
        objects.put.assert_not_awaited()
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            self.assertEqual((run.visit, run.node_id), (1, "fetch"))
            self.assertIsNone(visit.output_digest)
            self.assertIsNone(await db.get(AgentGraphVisit, ("turn", 2)))

    async def test_stale_graph_policy_pins_and_guidance_refuse_before_io(self):
        for name in ("manifest_digest", "policy_digest"):
            binding = self.scope.graph.model_copy(update={name: "f" * 64})
            with self.assertRaises(PermissionError):
                await self.waits.advance(replace(self.scope, graph=binding), "turn")
        with (patch.object(self.database.goals, "acceptance_input_frontier", new=AsyncMock(return_value="new")),
              self.assertRaises(PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def test_revoked_actor_or_grant_refuses_before_io(self):
        with self.assertRaises(PermissionError):
            await self.waits.advance(replace(self.scope, grants=[]), "turn")
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=False))
        with self.assertRaises(PermissionError):
            await self.waits.advance(self.scope, "turn")
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=True))
        from app.connection_authority import set_policy

        await asyncio.to_thread(set_policy, self.store, self.service.security,
                                self.gitlab, False, False)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def test_hard_deadline_refuses_before_io(self):
        with patch("taskonaut.agent_graph_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(seconds=121)
            with self.assertRaises(PermissionError):
                await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def expire_wait(self):
        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(self.scope.graph)))
            state = json.loads(self.database.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.database.security.seal(state)

    async def test_expiry_during_preflight_refuses_before_http(self):
        original = self.service.credentials

        async def expire_then_credentials(*args, **kwargs):
            credentials = await original(*args, **kwargs)
            await self.expire_wait()
            return credentials

        with (patch.object(self.service, "credentials", side_effect=expire_then_credentials),
              self.assertRaises(PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(self.calls, [])

    async def test_revocation_after_provider_cannot_settle_success(self):
        async def revoke(*args, **kwargs):
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(enabled=False))

        capture = AsyncMock()
        capture.retain.side_effect = revoke
        self.service.source_captures = capture
        with self.assertRaises(PermissionError):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertNotEqual(progress.state, "satisfied")

    async def test_expiry_after_provider_cannot_settle_success(self):
        capture = AsyncMock()

        async def expire(*args, **kwargs):
            await self.expire_wait()

        capture.retain.side_effect = expire
        self.service.source_captures = capture
        with self.assertRaises(PermissionError):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertNotEqual(progress.state, "satisfied")

    async def test_changed_actor_generation_or_role_refuses_read_and_recovery_before_io(self):
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=PermissionError("not dispatched"))),
              self.assertRaises(PermissionError)):
            await self.waits.advance(self.scope, "turn")
        for field, changed, original in (("auth_version", 2, 1), ("role", "member", "admin")):
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(**{field: changed}))
            for recover in (False, True):
                with self.assertRaises(PermissionError):
                    await self.waits.advance(self.scope, "turn", recover=recover)
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(**{field: original}))
        self.assertEqual(self.calls, [])

    async def assert_actor_change_during_read_refused(self, field, value):
        capture = AsyncMock()

        async def change(*args, **kwargs):
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(**{field: value}))

        capture.retain.side_effect = change
        self.service.source_captures = capture
        with self.assertRaises(PermissionError):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertNotEqual(progress.state, "satisfied")

    async def test_auth_version_change_during_read_cannot_settle_success(self):
        await self.assert_actor_change_during_read_refused("auth_version", 2)

    async def test_role_change_during_read_cannot_settle_success(self):
        await self.assert_actor_change_during_read_refused("role", "member")

    async def test_actor_change_after_read_before_settlement_is_denied(self):
        original = self.service.execution.tool

        async def change_after_read(*args, **kwargs):
            result = await original(*args, **kwargs)
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(auth_version=2))
            return result

        with (patch.object(self.service.execution, "tool", side_effect=change_after_read),
              self.assertRaises(PermissionError)):
            await self.waits.advance(self.scope, "turn")
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            progress = await self.waits.progress(db, self.scope.graph)
        self.assertNotEqual(progress.state, "satisfied")
