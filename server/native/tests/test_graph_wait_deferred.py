"""Regression coverage for authority retained across a pending answer."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter, DeferredToolRequests
from pydantic_ai.messages import ToolCallPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    ConditionNode,
    GraphBinding,
    GraphReference,
    GraphWaitProgress,
    WaitDecision,
    WaitNode,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.contracts import Grant, PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.goals import Goals
from taskonaut.graph_wait_deferred import GraphWaitDeferred
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Effect, Event, Session, Turn, User
from taskonaut.questions import text_results
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore


class ResumeGoalBindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(lambda conn: Goal.__table__.create(conn))
            await connection.run_sync(lambda conn: GoalTurn.__table__.create(conn))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.goals = Goals(SimpleNamespace())

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_resume_never_adopts_new_goal_or_new_generation(self):
        async with self.sessions.begin() as db:
            db.add(Goal(session_id="session", owner_id="actor", auth_version=1,
                        objective="goal", status="active", generation=2, model="model",
                        connections="[]", grants_key="key"))
        turn = SimpleNamespace(id="answer", session_id="session", actor_id="actor",
                               model="model", connections="[]")
        async with self.sessions.begin() as db:
            await self.goals.bind(db, turn, resumed_from="old")
            self.assertIsNone(await db.get(GoalTurn, "answer"))
            db.add(GoalTurn(turn_id="old", session_id="session", generation=1))
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as error:
                await self.goals.bind(db, turn, resumed_from="old")
            self.assertEqual(error.exception.status_code, 409)
            self.assertIsNone(await db.get(GoalTurn, "answer"))

    async def test_resume_preserves_original_generation_when_goal_is_paused(self):
        async with self.sessions.begin() as db:
            db.add(Goal(session_id="session", owner_id="actor", auth_version=1,
                        objective="goal", status="paused", generation=1, model="model",
                        connections="[]", grants_key="key"))
            db.add(GoalTurn(turn_id="old", session_id="session", generation=1))
        turn = SimpleNamespace(id="answer", session_id="session", actor_id="actor",
                               model="model", connections="[]")
        async with self.sessions.begin() as db:
            await self.goals.bind(db, turn, resumed_from="old")
            await db.flush()
            self.assertEqual((await db.get(GoalTurn, "answer")).generation, 1)


class NativeWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())
        self.scope = RunScope("session", "turn", "actor", "model", graph=GraphBinding(
            run_id="turn", graph=GraphReference(id="graph", revision=1), revision_digest="a" * 64,
            manifest_digest="b" * 64, policy_digest="c" * 64, node_id="wait", visit=1,
            selection=ModelSelection(model="model", effort=None),
        ))
        self.database = SimpleNamespace(
            sessions=self.sessions, security=self.security, authorize_scope=AsyncMock(),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            graphs=SimpleNamespace(lock_run=AsyncMock(), authorize=AsyncMock()),
            goals=SimpleNamespace(acceptance_input_frontier=AsyncMock(return_value="turn"),
                                  authorize=AsyncMock(return_value=None)),
            swarms=SimpleNamespace(authorize=AsyncMock()),
        )
        self.service = GraphWaitDeferred(self.database)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def setup_wait(self, kind):
        wait = {"kind": kind, "question" if kind == "question" else "message": "Continue?"}
        node = WaitNode(id="wait", label="Wait", wait=wait, timeout_seconds=30, reason="Need input",
                        outcomes=("satisfied", "timeout", "unavailable"))
        self.database.graphs.authorize.return_value = node
        current = datetime.now(UTC)
        progress = GraphWaitProgress(wait_id="graph-wait:turn:1", mode=kind, node_id="wait", visit=1,
                                     started_at=current.isoformat(), deadline=(current + timedelta(seconds=30)).isoformat(),
                                     state="deferred", reason="Need input")
        decision = WaitDecision(kind="defer", wait_id=progress.wait_id, progress=progress)
        state = {"binding": {"manifest_digest": "b" * 64, "policy_digest": "c" * 64, "node_id": "wait",
                             "visit": 1, "run_id": "turn", "actor_id": "actor", "actor_auth_version": 1,
                             "actor_role": "admin", "input_id": "turn",
                             "goal_generation": None, "goal_contract": None, "swarm_id": None},
                 "progress": progress.model_dump(mode="json")}
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            db.add(Session(id="session", owner_id="actor", model="model", visibility="private",
                           status="running", active_turn="turn"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="fp", prompt=self.security.seal(""), model="model",
                        status="running", workflow_id="workflow"))
            db.add(Event(session_id="session", turn_id="turn", kind="graph_wait", identity=progress.wait_id,
                         content=self.security.seal(state)))
        prepared = PreparedTurn(scope=self.scope, prompt="")
        serialized = await self.service.prepare(prepared, decision)
        self.assertEqual(serialized, await self.service.prepare(prepared, decision))
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.conversation = self.security.seal(serialized)
            turn.status = "waiting"
            (await db.get(Session, "session")).status = "waiting"
        return prepared, serialized

    async def test_question_native_result_forgery_and_late_response(self):
        prepared, serialized = await self.setup_wait("question")
        pending = ConversationTypeAdapter.validate_json(serialized).deferred_tool_requests
        call = pending.calls[0]
        self.assertEqual(call.tool_name, "ask_user_question")
        good = {"calls": {call.tool_call_id: {"Question": ["answer"]}}, "approvals": {}, "metadata": {}}
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, {"calls": {"forged": "answer"}})
            resolved = await self.service.validate_resume(db, turn, prepared, good)
            self.service.finish_resume(resolved, Turn(id="resumed"))
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, good)
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["resolution"]["data"], {"answer": "answer"})
            state.pop("resolution")
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, good)

    async def test_approval_decline_and_trusted_expiry(self):
        prepared, serialized = await self.setup_wait("approval")
        call = ConversationTypeAdapter.validate_json(serialized).deferred_tool_requests.approvals[0]
        results = {"calls": {}, "approvals": {call.tool_call_id: False}, "metadata": {}}
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results, expiry=True)
            decision = await self.service.validate_resume(db, turn, prepared, results)
            self.assertEqual(decision[2], "unavailable")
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            decision = await self.service.validate_resume(db, turn, prepared, results, expiry=True)
            self.assertEqual(decision[2], "timeout")

    async def test_approval_acceptance_and_authority_fences(self):
        prepared, serialized = await self.setup_wait("approval")
        call = ConversationTypeAdapter.validate_json(serialized).deferred_tool_requests.approvals[0]
        results = {"calls": {}, "approvals": {call.tool_call_id: True}, "metadata": {}}
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            self.assertEqual((await self.service.validate_resume(db, turn, prepared, results))[2], "satisfied")
            self.database.goals.acceptance_input_frontier.return_value = "new-guidance"
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results)
            self.database.goals.acceptance_input_frontier.return_value = "turn"
            self.database.graphs.authorize.side_effect = PermissionError("graph changed")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results)
            self.database.graphs.authorize.side_effect = None
            self.database.swarms.authorize.side_effect = PermissionError("swarm changed")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results)

    async def test_question_expiry_requires_server_marker_and_due_time(self):
        from pydantic_ai_harness.ask_user import TIMED_OUT

        prepared, serialized = await self.setup_wait("question")
        call = ConversationTypeAdapter.validate_json(serialized).deferred_tool_requests.calls[0]
        results = {"calls": {call.tool_call_id: TIMED_OUT}, "approvals": {}, "metadata": {}}
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results)
            with self.assertRaises(HTTPException):
                await self.service.validate_resume(db, turn, prepared, results, expiry=True)
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            self.assertEqual((await self.service.validate_resume(db, turn, prepared, results, expiry=True))[2], "timeout")

    async def test_existing_optional_question_uses_ordinary_expiry_path(self):
        from taskonaut.questions import expire_deferred_requests

        call = ToolCallPart("ask_user_question", {"questions": [{"header": "Question", "question": "Choose?",
            "options": [{"label": "Yes"}, {"label": "No"}]}]}, tool_call_id="optional")
        pending = DeferredToolRequests(calls=[call], metadata={"optional": {"taskonaut_question_required": False}})
        conversation = ConversationTypeAdapter.dump_json(Conversation(deferred_tool_requests=pending)).decode()
        self.database._saved_product_grant = AsyncMock(return_value=None)
        self.database.resume = AsyncMock()
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            db.add(Session(id="session", owner_id="actor", model="model", status="waiting", active_turn="turn"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="fp", prompt=self.security.seal(""), model="model", status="waiting",
                        workflow_id="workflow", conversation=self.security.seal(conversation)))
            db.add(Event(session_id="session", turn_id="turn", kind="optional_question", identity="optional-question:turn",
                         content=self.security.seal({"deadline": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()})))
        await expire_deferred_requests(self.database)
        self.database.resume.assert_awaited_once()
        self.assertFalse(self.database.resume.await_args.kwargs["_trusted_wait_expiry"])


class DatabaseResumeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.security = Security(Fernet.generate_key())
        directory = tempfile.TemporaryDirectory(prefix="graph-wait-consume-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), database_url="sqlite+aiosqlite:///:memory:",
                            product_mode="standalone", database_schema="")
        self.database = Database(settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.database.swarms.admit = AsyncMock(return_value=None)
        self.database.swarms.authorize = AsyncMock(return_value=None)
        self.database.prefetch_session_audiences = AsyncMock()
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
        wait = ({"kind": "approval", "message": "Acknowledge this wait"}
                if self._testMethodName.startswith("test_approval") else {"kind": "question", "question": "What next?"})
        self.node = WaitNode(id="wait", label="Wait", wait=wait,
                             timeout_seconds=30, reason="Need input", outcomes=("satisfied", "timeout", "unavailable"))
        successor = self._testMethodName.startswith(("test_successor", "test_guidance", "test_approval_history"))
        condition = ConditionNode(id="condition", label="Condition", predicate="True",
                                  outcomes=("true", "false", "missing", "error"))
        edges = [AgentEdge(id=f"edge{i}", source_node_id="wait", on_outcome=outcome,
                           target_node_id="condition" if successor and outcome == "satisfied" else None)
                 for i, outcome in enumerate(self.node.outcomes)]
        if successor:
            edges.extend(AgentEdge(id=f"condition{i}", source_node_id="condition", on_outcome=outcome,
                                   target_node_id=None) for i, outcome in enumerate(condition.outcomes))
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="wait",
                                          nodes=(self.node, condition) if successor else (self.node,), edges=tuple(edges))
        routes = self.database.graphs.route_pins(definition)
        current = datetime.now(UTC)
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="model", visibility="private",
                           status="running", active_turn="turn"))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="model", status="running",
                        request_key="request", request_fingerprint="request", prompt=self.security.seal(""),
                        workflow_id="turn", connections="[]"))
            await db.flush()
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.database.graphs.manifest_digest(definition, routes),
                deadline=(current + timedelta(hours=1)).isoformat()))
            await db.flush()
            db.add(AgentGraphRun(turn_id="turn", node_id="wait", visit=1, transitions=0, state="active"))
            await db.flush()
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="wait", started_at=current.isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, "turn")
        self.scope = RunScope("session", "turn", "actor", "model", visibility="private", graph=binding)
        original_input = "turn"
        if self._testMethodName == "test_guidance_original_input_survives_human_answer":
            original_input = "prior-guidance"
            await self.admit_guidance("turn", original_input)
        self.prepared = PreparedTurn(scope=self.scope, prompt="", graph_node=self.node,
                                     guidance_input_id=original_input if original_input != "turn" else None)
        from taskonaut.agent_graph_wait import GraphWaits

        decision = await GraphWaits(self.database).advance(self.scope, original_input)
        conversation = await GraphWaitDeferred(self.database).prepare(self.prepared, decision)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(self.prepared))
        self.conversation = conversation
        if self._testMethodName.startswith("test_settlement"):
            return
        accepted = await self.database.answers.save_result(
            self.scope, conversation=conversation, output="", workspace=None, usage={}, deferred=True,
        )
        self.assertTrue(accepted)

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    async def admit_guidance(self, parent_id, guidance_id):
        """Use the native admission receipt with the parent's immutable graph identity."""
        async with self.database.sessions.begin() as db:
            parent = await db.get(Turn, parent_id)
            original = await db.get(AgentGraphAdmission, parent_id)
            session = await db.get(Session, parent.session_id)
            session.revision += 1
            guidance = Turn(id=guidance_id, session_id=parent.session_id, actor_id=parent.actor_id,
                            model=parent.model, connections=parent.connections, parent_turn=parent_id,
                            status="steering", mode="asap", request_key=guidance_id, request_fingerprint=guidance_id,
                            prompt=self.security.seal("New authenticated guidance"), workflow_id=f"workflow-{guidance_id}")
            db.add(guidance)
            await db.flush()
            db.add(AgentGraphAdmission(
                turn_id=guidance_id, root_turn_id=guidance_id, graph_id=original.graph_id,
                revision=original.revision, revision_digest=original.revision_digest,
                manifest=original.manifest, routes=original.routes,
                manifest_digest=original.manifest_digest, deadline=original.deadline,
            ))
            await self.database._record_guidance(db, guidance, session.revision)

    async def test_text_reply_resumes_exact_visit_without_model(self):
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "Proceed carefully")
        turn = await self.database.resume(self.user, "session", "turn", "reply", results)
        self.assertNotEqual(turn.id, "turn")
        self.assertEqual((await self.database.resume(self.user, "session", "turn", "reply", results)).id, turn.id)
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "duplicate", results)
        async with self.database.sessions() as db:
            old, session = await db.get(Turn, "turn"), await db.get(Session, "session")
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            self.assertEqual(old.status, "resumed")
            self.assertEqual(session.active_turn, turn.id)
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["resolution"]["turn_id"], turn.id)
            self.assertEqual(state["resolution"]["data"], {"answer": "Proceed carefully"})
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        resumed = await self.database.prepare(turn.id)
        from taskonaut.agent_graph_wait import GraphWaits

        resumed_scope = replace(self.scope, turn_id=turn.id)
        decision = await GraphWaits(self.database).advance(resumed_scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        self.assertEqual(decision.result.data, {"answer": "Proceed carefully"})
        consumed_json = await GraphWaitDeferred(self.database).conversation(resumed)
        self.assertEqual(consumed_json, await GraphWaitDeferred(self.database).conversation(resumed))
        consumed = ConversationTypeAdapter.validate_json(consumed_json)
        self.assertIsNone(consumed.deferred_tool_requests)

    async def test_expiry_resumes_through_native_answer_and_fences_late_text(self):
        from taskonaut.questions import expire_deferred_requests

        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "late", text_results(pending, "late"))
        await expire_deferred_requests(self.database)
        async with self.database.sessions() as db:
            session = await db.get(Session, "session")
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["resolution"]["outcome"], "timeout")
            self.assertEqual(session.active_turn, state["resolution"]["turn_id"])

    async def test_admitted_answer_beats_later_authored_timeout(self):
        from taskonaut.agent_graph_wait import GraphWaits

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        turn = await self.database.resume(self.user, "session", "turn", "reply", text_results(pending, "answer"))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "running"
            (await db.get(Session, "session")).status = "running"
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            state["resolution"]["accepted_at"] = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
            event.content = self.security.seal(state)
        decision = await GraphWaits(self.database).advance(replace(self.scope, turn_id=turn.id), turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))

    async def test_hard_deadline_fails_wait_without_successor(self):
        from taskonaut.questions import expire_deferred_requests

        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.started_at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        await expire_deferred_requests(self.database)
        async with self.database.sessions() as db:
            turn, session = await db.get(Turn, "turn"), await db.get(Session, "session")
            self.assertEqual((turn.status, session.status, session.active_turn), ("failed", "failed", None))

    async def test_stopped_session_rejects_answer_before_publication(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).status = "stopped"
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "reply", text_results(pending, "answer"))
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            self.assertNotIn("resolution", json.loads(self.security.unseal(event.content)))

    async def test_approval_positive_resumes_and_never_grants_effect(self):
        from pydantic_ai import DeferredToolResults

        from taskonaut.agent_graph_wait import GraphWaits

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        call = pending.approvals[0]
        self.assertEqual(call.tool_name, "acknowledge_graph_wait")
        results = TypeAdapter(DeferredToolResults).dump_python(
            pending.build_results(approvals={call.tool_call_id: True}), mode="json",
        )
        turn = await self.database.resume(self.user, "session", "turn", "ack", results)
        objects = ObjectStore(self.database.settings, self.security)
        frontier = await self.database.graphs.frontier(turn.id, objects)
        self.assertEqual((frontier.status, frontier.ready_visits), ("serial", ()))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        prepared = await self.database.prepare(turn.id)
        self.assertEqual(prepared.scope.graph, self.scope.graph)
        decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        conversation = await GraphWaitDeferred(self.database).conversation(prepared)
        self.assertTrue(await self.database.graphs.complete(prepared.scope, decision.result, conversation, objects))
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual((state["resolution"]["outcome"], state["resolution"]["turn_id"]), ("satisfied", turn.id))
            self.assertEqual(list(await db.scalars(select(Effect))), [])

    async def test_approval_history_stays_on_the_answer_workflow(self):
        from pydantic_ai import DeferredToolResults

        from taskonaut.agent_graph_wait import GraphWaits
        from taskonaut.history_handoff import AgentCheckpoint, load_history_checkpoint, save_history_checkpoint

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = TypeAdapter(DeferredToolResults).dump_python(
            pending.build_results(approvals={pending.approvals[0].tool_call_id: True}), mode="json",
        )
        turn = await self.database.resume(self.user, "session", "turn", "ack", results)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        prepared = await self.database.prepare(turn.id)
        decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        conversation = await GraphWaitDeferred(self.database).conversation(prepared)
        objects = ObjectStore(self.database.settings, self.security)
        self.assertFalse(await self.database.graphs.complete(prepared.scope, decision.result, conversation, objects))
        successor = await self.database.graphs.begin(await self.database.prepare(turn.id), objects)
        scope = successor.scope
        self.assertEqual((scope.turn_id, scope.graph.run_id, scope.graph.visit), (turn.id, "turn", 2))
        checkpoint = AgentCheckpoint(
            prepared=successor,
            conversation=ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.conversation_id)).decode(),
            workspace=None, run_step=1, output_retries_used=0,
        )
        runtime = SimpleNamespace(database=self.database, objects=objects, security=self.security)
        with patch("taskonaut.runtime.current", return_value=runtime):
            saved = await save_history_checkpoint(checkpoint)
            self.assertIsNotNone(saved.reference)
            child = SimpleNamespace(workflow_id="taskonaut-root-visit:turn:2")
            with patch("temporalio.activity.info", return_value=child), self.assertRaises(PermissionError):
                await load_history_checkpoint(turn.id, saved.reference, check_caller=True)
            own = SimpleNamespace(workflow_id=turn.workflow_id)
            with patch("temporalio.activity.info", return_value=own):
                with self.assertRaises(PermissionError):
                    await load_history_checkpoint(turn.id, saved.reference, "foreign-parent", check_caller=True)
                async with self.database.sessions() as db:
                    self.assertIsNone(await db.scalar(select(Event.id).where(Event.kind == "history_segment")))
                loaded = await load_history_checkpoint(turn.id, saved.reference, check_caller=True)
        self.assertEqual(loaded.prepared.scope.graph, scope.graph)
        self.assertEqual(loaded.prepared.scope.history_segment, scope.history_segment + 1)
        async with self.database.sessions() as db:
            receipt = await db.scalar(select(Event).where(
                Event.identity == f"history_segment:{loaded.prepared.scope.root_run_id}",
            ))
            self.assertEqual((receipt.session_id, receipt.turn_id), ("session", turn.id))

    async def test_approval_expiry_uses_timeout_not_decline(self):
        from taskonaut.questions import expire_deferred_requests

        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            state["progress"]["deadline"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            event.content = self.security.seal(state)
        await expire_deferred_requests(self.database)
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["resolution"]["outcome"], "timeout")

    async def test_approval_decline_is_unavailable(self):
        from pydantic_ai import DeferredToolResults

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = TypeAdapter(DeferredToolResults).dump_python(
            pending.build_results(approvals={pending.approvals[0].tool_call_id: False}), mode="json",
        )
        await self.database.resume(self.user, "session", "turn", "decline", results)
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            self.assertEqual(json.loads(self.security.unseal(event.content))["resolution"]["outcome"], "unavailable")

    async def test_revoked_actor_and_changed_graph_cursor_reject_before_resume(self):
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "answer")
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).enabled = False
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).enabled = True
            (await db.get(AgentGraphRun, "turn")).visit = 2
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            self.assertNotIn("resolution", json.loads(self.security.unseal(event.content)))

    async def test_changed_grant_and_new_goal_reject_before_resume(self):
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "answer")
        with patch.object(self.database, "scope_grants", new=AsyncMock(return_value=[
            Grant(id="changed", kind="gitlab", revision=1, credential="sealed"),
        ])), self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions.begin() as db:
            db.add(Goal(session_id="session", owner_id="actor", auth_version=1, objective="goal", status="active",
                        generation=1, model="model", connections="[]", grants_key=self.scope.grants_key))
        with self.assertRaises(HTTPException):
            await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            self.assertNotIn("resolution", json.loads(self.security.unseal(event.content)))

    async def assert_fresh_actor_cannot_adopt_wait(self, *, version=None, role=None):
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "answer")
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            if version is not None:
                actor.auth_version = version
            if role is not None:
                actor.role = role
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
        self.assertEqual(actor.auth_version, version if version is not None else 1)
        self.assertEqual(actor.role, role if role is not None else "admin")
        with self.assertRaises(HTTPException) as error:
            await self.database.resume(actor, "session", "turn", "fresh-login", results)
        self.assertEqual(error.exception.detail, "The wait requester's authentication or role changed.")
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual((state["binding"]["actor_auth_version"], state["binding"]["actor_role"]), (1, "admin"))
            self.assertNotIn("resolution", state)
            self.assertEqual((await db.get(Session, "session")).active_turn, "turn")

    async def test_fresh_login_cannot_adopt_old_wait(self):
        await self.assert_fresh_actor_cannot_adopt_wait(version=2)

    async def test_fresh_actor_with_changed_role_cannot_adopt_old_wait(self):
        await self.assert_fresh_actor_cannot_adopt_wait(role="member")

    async def test_consumption_rechecks_pinned_actor_after_resume(self):
        from taskonaut.agent_graph_wait import GraphWaits

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "answer")
        turn = await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        prepared = await self.database.prepare(turn.id)
        scope = replace(self.scope, turn_id=turn.id)
        await GraphWaits(self.database).advance(scope, turn.id)
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).auth_version = 2
        with self.assertRaisesRegex(PermissionError, "authentication or role changed"):
            await GraphWaitDeferred(self.database).conversation(prepared)

    async def test_settlement_rejects_revoked_requester(self):
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).enabled = False
        with self.assertRaises(PermissionError):
            await self.database.answers.save_result(
                self.scope, conversation=self.conversation, output="", workspace=None, usage={}, deferred=True,
            )
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "turn")).status, "running")

    async def test_settlement_rejects_changed_requester_role(self):
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).role = "member"
        with self.assertRaises(PermissionError):
            await self.database.answers.save_result(
                self.scope, conversation=self.conversation, output="", workspace=None, usage={}, deferred=True,
            )

    async def test_successor_preparation_never_replays_human_result(self):
        from taskonaut.agent_graph_wait import GraphWaits

        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        results = text_results(pending, "proceed")
        turn = await self.database.resume(self.user, "session", "turn", "reply", results)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        original = await self.database.prepare(turn.id)
        decision = await GraphWaits(self.database).advance(original.scope, turn.id)
        self.assertEqual(decision.kind, "complete")
        service = GraphWaitDeferred(self.database)
        consumed = await service.conversation(original)
        self.assertEqual(consumed, await service.conversation(original))
        with self.assertRaises(PermissionError):
            await service.conversation(replace(original, deferred_results={"calls": {}, "approvals": {}, "metadata": {}}))
        objects = ObjectStore(self.database.settings, self.security)
        self.assertFalse(await self.database.graphs.complete(original.scope, decision.result, consumed, objects))
        retained = await self.database.prepare(turn.id)
        self.assertIsNone(retained.deferred_results)
        native = ConversationTypeAdapter.validate_json(retained.conversation)
        self.assertIsNone(native.deferred_tool_requests)
        self.assertEqual(native.messages[-1].parts[0].tool_call_id, pending.calls[0].tool_call_id)
        async with self.database.sessions() as db:
            resumed = await db.get(Turn, turn.id)
            self.assertIsNone(resumed.deferred_results)
            self.assertEqual(self.security.unseal(resumed.conversation).decode(), consumed)
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["deferred"]["conversation"], self.conversation)
            self.assertEqual(state["resolution"]["turn_id"], turn.id)
        successor = await self.database.graphs.begin(retained, objects)
        self.assertEqual(successor.graph_node.id, "condition")
        self.assertIsNone(successor.deferred_results)
        if successor.conversation is not None:
            self.assertIsNone(ConversationTypeAdapter.validate_json(successor.conversation).deferred_tool_requests)

    async def start_human_answer(self):
        pending = ConversationTypeAdapter.validate_json(self.conversation).deferred_tool_requests
        turn = await self.database.resume(self.user, "session", "turn", "human-answer", text_results(pending, "answer"))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
        prepared = await self.database.prepare(turn.id)
        objects = ObjectStore(self.database.settings, self.security)
        return turn, await self.database.graphs.begin(prepared, objects), objects

    async def test_guidance_original_input_survives_human_answer(self):
        from taskonaut.agent_graph_wait import GraphWaits

        async with self.database.sessions() as db:
            self.assertEqual(await self.database.latest_guidance(db, "turn"), "prior-guidance")
            self.assertEqual(await self.database.goals.acceptance_input_frontier(db, "turn"), "prior-guidance")
        turn, prepared, objects = await self.start_human_answer()
        self.assertEqual(prepared.guidance_input_id or prepared.scope.turn_id, turn.id)
        decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        conversation = await GraphWaitDeferred(self.database).conversation(prepared)
        self.assertFalse(await self.database.graphs.complete(prepared.scope, decision.result, conversation, objects))
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["binding"]["input_id"], "prior-guidance")
            self.assertEqual(state["resolution"]["turn_id"], turn.id)
            self.assertEqual((await db.get(AgentGraphRun, "turn")).node_id, "condition")

    async def test_guidance_after_advance_prevents_completion_and_successor(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared, objects = await self.start_human_answer()
        decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        conversation = await GraphWaitDeferred(self.database).conversation(prepared)
        await self.admit_guidance(turn.id, "later-guidance")
        with self.assertRaises(PermissionError):
            await self.database.graphs.complete(prepared.scope, decision.result, conversation, objects)
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            self.assertEqual((run.node_id, run.visit, visit.output, visit.output_digest), ("wait", 1, None, None))

    async def test_guidance_before_advance_cannot_authorize_old_answer(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared, _ = await self.start_human_answer()
        await self.admit_guidance(turn.id, "later-guidance")
        # Use the current authenticated frontier: it must not be treated as the old answer.
        async with self.database.sessions() as db:
            frontier = await self.database.goals.acceptance_input_frontier(db, turn.id)
        self.assertEqual(frontier, "later-guidance")
        with self.assertRaises(PermissionError):
            await GraphWaits(self.database).advance(prepared.scope, frontier)
        async with self.database.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:1"))
            state = json.loads(self.security.unseal(event.content))
            self.assertEqual(state["resolution"]["turn_id"], turn.id)
            self.assertEqual(state["progress"]["state"], "deferred")
