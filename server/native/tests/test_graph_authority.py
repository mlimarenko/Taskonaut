"""Retained graph authority narrows one existing graph accounting root."""

import asyncio
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx2 as httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import ValidationError
from pydantic_ai import Conversation, ConversationTypeAdapter, RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage
from sqlalchemy import event, select
from taskonaut.agent import DurableQuestions, builtin_definition_digest, builtin_definition_snapshot
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    DeterministicNode,
    GraphAuthorityPolicy,
    GraphLimits,
    ModelSelection,
    NodeResult,
    PredicateWait,
    WaitNode,
    WorkspaceCommandSpec,
    WorkspaceNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphReservation,
    AgentGraphRevision,
)
from taskonaut.agent_graph_runtime import permits, permits_wire_tool
from taskonaut.agent_graph_service import AgentGraphs, GraphBudgetExceeded
from taskonaut.contracts import MAX_OUTPUT_HOLD, Grant, NativeToolInvocation, RunScope
from taskonaut.database import Database
from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    FallbackAttempt,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
)
from taskonaut.models import Connection, Session, Turn, User
from taskonaut.product_identity import ProductGrant
from taskonaut.product_inference import ProductInferenceRequest, ProductInferenceService
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.workspace_operations import WorkspaceOperations


def _gitlab_product_policy(project_id: str = "1", excluded: tuple[str, ...] = ()) -> str:
    """A GitLab product-grant policy in the shape deployment stores it."""
    return json.dumps({
        "require_approval": False,
        "excluded_tools": list(excluded),
        "product": {
            "provider": "gitlab", "personal_owner": False, "access": "project",
            "project_id": project_id,
        },
    })


SYNTHETIC_MODEL = "synthetic-graph-model"


class YouTrackIssueAuthorityTests(unittest.TestCase):
    def test_fallback_effort_is_optional_and_requires_a_model(self):
        node = AgentNode(id="agent", label="Agent", outcomes=("done",),
                         selection=ModelSelection(model="primary"), fallback_model="reserve")
        self.assertNotIn("fallback_effort", node.model_dump(mode="json"))
        with self.assertRaises(ValidationError):
            AgentNode(id="agent", label="Agent", outcomes=("done",),
                      selection=ModelSelection(model="primary"), fallback_effort="high")
        configured = AgentNode.model_validate({**node.model_dump(), "fallback_effort": "high"})
        self.assertEqual(configured.model_selections()[1].effort, "high")

    def test_child_cannot_drop_or_replace_issue_scope(self):
        policy = GraphAuthorityPolicy(
            models=(), tools=(), capability_pins=(), grants=("grant-a",),
            youtrack_issue={"grant_id": "grant-a", "issue_id": "ABC-123"},
            deadline=datetime.now(UTC) + timedelta(hours=1),
            visits=1, transitions=1, model_steps=0, inference_requests=0,
            tool_calls=0, output_bytes=1,
        )
        child = AgentGraphs._narrowed_policy(None, policy, (set(), set(), set()), policy.deadline, GraphLimits())
        self.assertEqual(child.youtrack_issue, policy.youtrack_issue)
        self.assertTrue(AgentGraphs._authority_narrows(policy, child))
        self.assertFalse(AgentGraphs._authority_narrows(
            policy, child.model_copy(update={"youtrack_issue": None}),
        ))
        other = policy.youtrack_issue.model_copy(update={"issue_id": "ABC-124"})
        self.assertFalse(AgentGraphs._authority_narrows(
            policy, child.model_copy(update={"youtrack_issue": other}),
        ))
        self.assertEqual(GraphAuthorityPolicy.model_validate_json(child.model_dump_json()), child)

    def test_scope_accepts_only_canonical_issue_ids(self):
        from taskonaut.agent_graph_contracts import YouTrackIssueScope

        for issue_id in ("ABC-123", "PROJECT_1-2"):
            self.assertEqual(YouTrackIssueScope(grant_id="grant-a", issue_id=issue_id).issue_id, issue_id)
        for issue_id in ("1-2", "ABC-A-2", "abc-123", "ABC-0", "https://example.test/ABC-123"):
            with self.subTest(issue_id=issue_id), self.assertRaises(ValidationError):
                YouTrackIssueScope(grant_id="grant-a", issue_id=issue_id)


def authority_settings(directory: tempfile.TemporaryDirectory, *additional_models: str) -> Settings:
    aliases = (SYNTHETIC_MODEL, *additional_models)
    # A cancelled accounting write drops the pooled in-memory connection and its schema.
    settings = Settings(
        _env_file=None, data_dir=Path(directory.name),
        database_url=f"sqlite+aiosqlite:///{directory.name}/authority.sqlite",
        product_mode="standalone", database_schema="", default_model=SYNTHETIC_MODEL,
        model_routes=[InferenceRoute(
            alias=alias, model=alias, transport="litellm",
            supported_efforts=("high",) if alias == "deepseek-flash" else None,
            supports_forced_tool_choice_with_thinking=alias != "deepseek-flash",
        ) for alias in aliases],
    )
    settings.provision_models(aliases)
    return settings


class NativeToolContractTests(unittest.TestCase):
    def test_prepared_question_definition_matches_the_admission_pin(self):
        toolset = DurableQuestions(answerer=None, id="ask_user").get_toolset()
        graphs = AgentGraphs(SimpleNamespace())
        graphs.native_toolsets = (toolset,)
        name = "ask_user_question"
        _, owner, pinned = graphs.builtin_snapshot(name)

        context = RunContext(deps=None, model=TestModel(), usage=RunUsage())
        prepared = asyncio.run(toolset.get_tools(context))[name].tool_def
        self.assertEqual(prepared.metadata, {"temporal": False})
        self.assertEqual(builtin_definition_digest(owner, prepared, {}), pinned)

    def test_static_definition_snapshot_does_not_enter_toolset(self):
        def read_text(path: str) -> str:
            return path

        toolset = FunctionToolset(tools=[read_text], id="file-test")
        with patch.object(toolset, "get_tools", side_effect=AssertionError("must not prepare")):
            definition, digest = builtin_definition_snapshot("read_text", [toolset], {"temporal": False})
        self.assertEqual(definition.name, "read_text")
        self.assertEqual(len(digest), 64)
        with self.assertRaises(PermissionError):
            builtin_definition_snapshot("absent", [toolset], {})
        with self.assertRaises(PermissionError):
            builtin_definition_snapshot("read_text", [toolset, toolset], {})

    def test_filesystem_snapshot_binds_static_restrictions_without_a_workspace(self):
        from pydantic_ai_harness.file_system import FileSystemToolset

        toolset = FileSystemToolset(id="filesystem-test", allowed_patterns=[], denied_patterns=[],
            max_read_lines=200, max_read_chars=10000, max_list_results=100,
            max_search_results=100, max_find_results=100, tools=("read_file",))
        _, digest = builtin_definition_snapshot("read_file", [toolset], {})
        toolset._patterns = replace(toolset._patterns, denied=("secret/**",))
        _, changed = builtin_definition_snapshot("read_file", [toolset], {})
        self.assertNotEqual(digest, changed)

    def test_definition_identity_binds_schema_owner_and_policy(self):
        definition = ToolDefinition(name="read_file", parameters_json_schema={"type": "object", "properties": {}})
        digest = builtin_definition_digest("filesystem", definition, {"temporal": False})
        self.assertEqual(digest, builtin_definition_digest("filesystem", definition, {"temporal": False}))
        self.assertNotEqual(digest, builtin_definition_digest("other", definition, {"temporal": False}))
        self.assertNotEqual(digest, builtin_definition_digest("filesystem", replace(definition, strict=True),
                                                               {"temporal": False}))
        self.assertNotEqual(digest, builtin_definition_digest("filesystem", definition, {"temporal": True}))
        with self.assertRaises(ValueError):
            builtin_definition_digest("filesystem", definition, {"opaque": object()})

    def test_invocation_rejects_unbounded_or_unknown_receipts(self):
        original = NativeToolInvocation.request_fingerprint(operation="read_file", grant_id=None,
            definition_digest="b" * 64, arguments={"path": "a"}, input_id="input")
        value = {"root_id": "root", "authority_id": "a" * 64, "visit": 1, "run_id": "run",
                 "call_id": "call", "operation": "read_file", "input_id": "input",
                 "definition_digest": "b" * 64, "arguments_json": '{"path":"a"}',
                 "fingerprint": original, "output_hold": 100}
        receipt = NativeToolInvocation.model_validate(value)
        self.assertEqual(NativeToolInvocation.model_validate_json(receipt.model_dump_json()), receipt)
        self.assertEqual(receipt.reservation_identity,
                         receipt.model_copy(update={"authority_id": "d" * 64}).reservation_identity)
        altered = NativeToolInvocation.request_fingerprint(operation="read_file", grant_id=None,
            definition_digest="b" * 64, arguments={"path": "b"}, input_id="input")
        self.assertNotEqual(original, altered)
        self.assertEqual(NativeToolInvocation.model_validate({**value, "output_hold": MAX_OUTPUT_HOLD}).output_hold,
                         MAX_OUTPUT_HOLD)
        with self.assertRaises(ValidationError):
            NativeToolInvocation.model_validate({**value, "output_hold": MAX_OUTPUT_HOLD + 1})
        with self.assertRaises(ValidationError):
            NativeToolInvocation.model_validate({**value, "untrusted": True})
        with self.assertRaises(ValidationError):
            NativeToolInvocation.model_validate({**value, "arguments_json": '{"path":"b"}'})
        with self.assertRaises(ValidationError):
            NativeToolInvocation.model_validate({**value, "arguments_json": '{ "path": "a" }'})
        with self.assertRaises(ValueError):
            NativeToolInvocation.canonical_arguments({"path": "é" * 524288})


class GraphAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="graph-authority-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        settings = authority_settings(directory)
        self.database = Database(settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(ProductInferenceRequest.metadata.create_all)
        node = DeterministicNode(id="fetch", label="Fetch", operation="gitlab_projects", grant_id="grant",
                                 outcomes=("success",))
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id=node.id, nodes=(node,),
                                          edges=(AgentEdge(id="end", source_node_id=node.id,
                                                           on_outcome="success", target_node_id=None),))
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="actor", kind="gitlab", name="GitLab", credential="sealed"))
            db.add(Session(id="session", owner_id="actor", model=settings.default_model, visibility="private",
                           surface="web", status="running"))
            await db.flush()
            turn = Turn(id="turn", session_id="session", actor_id="actor", model=settings.default_model, status="queued",
                        request_key="request", request_fingerprint="request", prompt=self.security.seal(""),
                        workflow_id="turn", connections='["grant"]')
            db.add(turn)
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = "turn"
            revision = AgentGraphRevision(graph_id="graph", revision=1, definition="{}", digest="a" * 64,
                                          author_id="actor")
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
            await db.flush()
            await self.database.graphs.admit(db, turn, revision, definition)
            binding, _ = await self.database.graphs.binding(db, "turn")
            self.scope = RunScope("session", "turn", "actor", settings.default_model, visibility="private", graph=binding,
                                  grants=[Grant(id="grant", kind="gitlab", revision=1, credential="sealed")])
            admission = await db.get(AgentGraphAdmission, "turn")
            self.policy = GraphAuthorityPolicy(models=(), tools=("gitlab_projects",), grants=("grant",),
                capability_pins=self.database.graphs.capability_pins(("gitlab_projects",)),
                deadline=datetime.now(UTC) + timedelta(minutes=5), visits=32, transitions=32,
                model_steps=3, inference_requests=3,
                tool_calls=2, output_bytes=10)
            root = await self.database.graphs.admit_root_authority(db, admission, self.scope, self.policy)
            self.root = replace(self.scope, authority_id=root.id)
            turn.status = "running"

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    async def test_narrow_reserve_and_settle_share_root(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            child = await graphs.narrow_authority(db, self.root, "child", self.policy)
            child_scope = replace(self.scope, authority_id=child.id)
            self.assertEqual(await graphs.authorize_authority(db, child_scope, operation="gitlab_projects",
                                                               grant_id="grant"), self.policy)
            await graphs.reserve(db, child_scope, "tool", "call", fingerprint="arguments-a")
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, child_scope, "tool", "call", fingerprint="arguments-a")
            with self.assertRaises(PermissionError):
                await graphs.reserve(db, child_scope, "tool", "call", fingerprint="arguments-b")
            with self.assertRaises(PermissionError):
                await graphs.reserve(db, self.root, "tool", "call", fingerprint="arguments-a")
            await graphs.reserve(db, self.root, "tool", "root-call", fingerprint="arguments-c")
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.reserve(db, child_scope, "tool", "extra", fingerprint="arguments-d")
            await graphs.reserve(db, child_scope, "output", "out", fingerprint="output", units=10)
            await db.flush()
            await graphs.settle_output(db, child_scope, "out", fingerprint="output", actual_bytes=4, result_digest="a" * 64)
        async with self.database.sessions.begin() as db:
            await graphs.settle_output(db, child_scope, "out", fingerprint="output", actual_bytes=4, result_digest="a" * 64)
            with self.assertRaises(PermissionError):
                await graphs.settle_output(db, child_scope, "out", fingerprint="output", actual_bytes=5, result_digest="a" * 64)
            await graphs.reserve(db, self.root, "output", "out2", fingerprint="output2", units=6)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation))).all()
            self.assertEqual(len(rows), 4)

    async def test_reservation_refusal_names_its_finite_allowance(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            for index in range(self.policy.model_steps):
                await graphs.reserve(
                    db, self.root, "model", f"inference:step-{index}", fingerprint=f"step-{index}",
                )
            with self.assertRaises(GraphBudgetExceeded) as model:
                await graphs.reserve(
                    db, self.root, "model", "inference:step-over", fingerprint="step-over",
                )
        self.assertEqual(model.exception.resource, "model_steps")
        async with self.database.sessions.begin() as db:
            for index in range(self.policy.tool_calls):
                await graphs.reserve(db, self.root, "tool", f"call-{index}", fingerprint=f"call-{index}")
            with self.assertRaises(GraphBudgetExceeded) as tool:
                await graphs.reserve(db, self.root, "tool", "call-over", fingerprint="call-over")
        self.assertEqual(tool.exception.resource, "other")

    async def test_each_model_attempt_holds_its_own_output(self):
        graphs = self.database.graphs
        identity = "inference:logical-operation"
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "model", identity, fingerprint="request")
            await graphs.reserve(db, self.root, "output", identity + ":output:attempt-1",
                                 fingerprint="request", units=10)
            await db.flush()
            await graphs.settle_output(db, self.root, identity + ":output:attempt-1",
                                       fingerprint="request", actual_bytes=0, result_digest="e" * 64)
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "output", identity + ":output:attempt-2",
                                 fingerprint="request", units=10)
            await db.flush()
            await graphs.settle_output(db, self.root, identity + ":output:attempt-2",
                                       fingerprint="request", actual_bytes=4, result_digest="f" * 64)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output"))).all()
            settled = {row.identity: row.settled_units for row in rows}
            self.assertIn(0, settled.values())
            self.assertIn(4, settled.values())

    async def test_grow_output_hold_refuses_insufficient_allowance_without_change(self):
        graphs = self.database.graphs
        identity = "inference:logical:output:attempt"
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "output", identity, fingerprint="request", units=9)
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.grow_output_hold(
                    db, self.root, identity, fingerprint="request", required_bytes=11,
                )
        async with self.database.sessions() as db:
            row = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output",
            ))
            self.assertEqual((row.reserved_units, row.settled_units), (9, None))

    async def test_grow_output_hold_requires_scoped_unsettled_reservation(self):
        graphs = self.database.graphs
        identity = "inference:logical:output:attempt"
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "output", identity, fingerprint="request", units=5)
            child = await graphs.narrow_authority(db, self.root, "growth-child", self.policy)
        child_scope = replace(self.root, authority_id=child.id)
        wrong_visit = replace(self.root, graph=self.root.graph.model_copy(update={"visit": 2}))
        wrong_run = replace(self.root, graph=self.root.graph.model_copy(update={"run_id": "other-run"}))
        cases = (
            ("wrong identity", self.root, "inference:logical:output:other", "request"),
            ("wrong fingerprint", self.root, identity, "other"),
            ("wrong visit", wrong_visit, identity, "request"),
            ("wrong run", wrong_run, identity, "request"),
            ("wrong authority", child_scope, identity, "request"),
            ("non-inference hold", self.root, "out", "request"),
        )
        for label, scope, target, fingerprint in cases:
            with self.subTest(case=label):
                async with self.database.sessions.begin() as db:
                    with self.assertRaises(PermissionError):
                        await graphs.grow_output_hold(
                            db, scope, target, fingerprint=fingerprint, required_bytes=6,
                        )
        async with self.database.sessions.begin() as db:
            await graphs.settle_output(
                db, self.root, identity, fingerprint="request", actual_bytes=4, result_digest="a" * 64,
            )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await graphs.grow_output_hold(
                    db, self.root, identity, fingerprint="request", required_bytes=6,
                )
        async with self.database.sessions() as db:
            row = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output",
            ))
            self.assertEqual((row.reserved_units, row.settled_units), (5, 4))

    async def test_widen_conflict_and_legacy_adoption_refused(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await graphs.narrow_authority(db, self.scope, "child", self.policy)
            with self.assertRaises(PermissionError):
                await graphs.narrow_authority(db, self.root, "child", self.policy.model_copy(update={"tool_calls": 3}))
            await graphs.narrow_authority(db, self.root, "child", self.policy)
            with self.assertRaises(PermissionError):
                await graphs.narrow_authority(db, self.root, "child", self.policy.model_copy(update={"tool_calls": 1}))
            admission = await db.get(AgentGraphAdmission, "turn")
            with self.assertRaises(PermissionError):
                await graphs.admit_root_authority(db, admission, self.scope, self.policy)

    async def test_authority_transition_limit_allows_its_allowance(self):
        graphs = self.database.graphs
        first = DeterministicNode(id="first", label="First", operation="gitlab_projects",
                                  grant_id="grant", outcomes=("success",))
        second = DeterministicNode(id="second", label="Second", operation="gitlab_projects",
                                   grant_id="grant", outcomes=("success",))
        definition = AgentGraphDefinition(
            id="two-step", name="Two step", entry_node_id="first", nodes=(first, second),
            edges=(
                AgentEdge(id="to-second", source_node_id="first", on_outcome="success",
                          target_node_id="second"),
                AgentEdge(id="end", source_node_id="second", on_outcome="success", target_node_id=None),
            ),
        )
        async with self.database.sessions.begin() as db:
            turn = Turn(id="turn-two", session_id="session", actor_id="actor",
                        model=self.database.settings.default_model, status="queued",
                        request_key="request-two", request_fingerprint="request-two",
                        prompt=self.security.seal(""), workflow_id="turn-two",
                        connections='["grant"]')
            db.add(turn)
            await db.flush()
            (await db.get(Session, "session")).active_turn = "turn-two"
            revision = AgentGraphRevision(graph_id="two-step", revision=1, definition="{}",
                                          digest="b" * 64, author_id="actor")
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
            await db.flush()
            await graphs.admit(db, turn, revision, definition)
            binding, _ = await graphs.binding(db, "turn-two")
            scope = RunScope("session", "turn-two", "actor", self.database.settings.default_model,
                             visibility="private", graph=binding,
                             grants=[Grant(id="grant", kind="gitlab", revision=1, credential="sealed")])
            admission = await db.get(AgentGraphAdmission, "turn-two")
            root = await graphs.admit_root_authority(
                db, admission, scope, self.policy.model_copy(update={"transitions": 1}),
            )
            turn.status = "running"
        scope = replace(scope, authority_id=root.id)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn-two")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="object"))
        # One narrowed transition is the whole allowance, so the first step must run.
        self.assertFalse(await graphs.complete(
            scope, NodeResult(outcome="success", summary="First done."), conversation, objects,
        ))
        async with self.database.sessions.begin() as db:
            later_binding, _ = await graphs.binding(db, "turn-two")
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.authorize_authority(db, replace(scope, graph=later_binding))

    async def test_large_deterministic_inputs_hash_fingerprint_for_reservation(self):
        from taskonaut.connections import require_reservations

        graphs = self.database.graphs
        large_inputs = {"payload": "x" * 80_000}
        expected_stored = hashlib.sha256(json.dumps(
            ["gitlab_projects", "grant", large_inputs],
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")).hexdigest()
        runtime = SimpleNamespace(
            product_connections=SimpleNamespace(
                execution=SimpleNamespace(
                    tool=AsyncMock(return_value={}),
                    recover_host_result=AsyncMock(),
                ),
            ),
        )
        with (
            patch.object(graphs, "resolve_inputs", return_value=large_inputs),
            patch("taskonaut.runtime.current", return_value=runtime),
            self.assertRaises(GraphBudgetExceeded),
        ):
            # Fixture policy has output_bytes=10; reservation still succeeds before output settlement.
            await graphs.execute_deterministic(self.root, input_id=self.root.turn_id)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == self.root.turn_id,
                AgentGraphReservation.kind == "tool",
            ))).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].fingerprint, expected_stored)
            await require_reservations(
                db, self.root, f"{self.root.turn_id}:visit:{self.root.graph.visit}", expected_stored, None,
            )

    async def test_active_deterministic_root_passes_live_authorization(self):
        self.assertEqual(len(await self.database.authorize_scope(self.root)), 1)

    async def test_activity_checks_one_live_visit_per_attempt_and_observes_revocation(self):
        from taskonaut.execution import AuthorizedActivity
        from temporalio.exceptions import ApplicationError
        from temporalio.worker import ExecuteActivityInput

        info = SimpleNamespace(activity_type="agent__taskonaut__probe__run")
        downstream = SimpleNamespace(execute_activity=AsyncMock(return_value="done"))
        interceptor = AuthorizedActivity(downstream, self.database)
        request = ExecuteActivityInput(fn=downstream.execute_activity, args=[self.root], executor=None, headers={})
        graphs = self.database.graphs
        with (
            patch("taskonaut.execution.activity.info", return_value=info),
            patch.object(graphs, "_authorize_visit", wraps=graphs._authorize_visit) as check,
        ):
            self.assertEqual(await interceptor.execute_activity(request), "done")
            check.assert_awaited_once()
            async with self.database.sessions.begin() as db:
                (await db.get(Connection, "grant")).enabled = False
            with self.assertRaises(ApplicationError) as denied:
                await interceptor.execute_activity(request)
            self.assertEqual(denied.exception.type, "TaskonautPermissionDenied")
            downstream.execute_activity.assert_awaited_once()

    async def test_live_authorization_reads_membership_once_and_rechecks_removal(self):
        from taskonaut.swarm_models import SwarmMember, SwarmMission, SwarmTurn

        scope = replace(self.root, swarm_id="session", swarm_name="lead")
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, scope.actor_id)
            db.add(SwarmMission(id=scope.session_id, owner_id=actor.id, auth_version=actor.auth_version,
                                request_key="mission", fingerprint="a" * 64, source_turn_id=scope.turn_id,
                                goal="Read projects", connections='["grant"]', grants_key=scope.grants_key))
            await db.flush()
            db.add(SwarmTurn(turn_id=scope.turn_id, mission_id=scope.session_id, generation=1, generated=False))
            db.add(SwarmMember(session_id=scope.session_id, mission_id=scope.session_id, name=scope.swarm_name,
                               model=scope.model, position=0))
        statements = []

        @event.listens_for(self.database.engine.sync_engine, "before_cursor_execute")
        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        self.assertEqual(len(await self.database.authorize_scope(scope)), 1)
        self.assertEqual(sum("taskonaut_swarm_members" in statement for statement in statements), 1)
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(SwarmMember, scope.session_id))
        with self.assertRaisesRegex(PermissionError, "swarm binding"):
            await self.database.authorize_scope(scope)

    async def test_search_pin_uses_configured_sdk_definition(self):
        from taskonaut.connection_catalog import ConnectionToolSearch, connection_search

        self.database.graphs.native_capabilities = (
            ConnectionToolSearch(strategy=connection_search, max_results=6, tool_description="Search tools"),
        )
        definition, _, digest = self.database.graphs.builtin_snapshot("search_tools")
        self.assertEqual(definition.name, "search_tools")
        self.assertEqual(self.database.graphs.capability_pins(("search_tools",))[0].digest, digest)

    async def test_live_grant_revocation_blocks_authority(self):
        async with self.database.sessions.begin() as db:
            child = await self.database.graphs.narrow_authority(db, self.root, "child", self.policy)
            scope = replace(self.scope, authority_id=child.id)
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            connection.enabled = False
        async with self.database.sessions.begin() as db:
            with self.assertRaises((PermissionError, HTTPException)):
                await self.database.authorize_scope(scope, db=db)

    async def test_reserved_output_settles_after_revocation_without_authorizing_dispatch(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            child = await graphs.narrow_authority(db, self.root, "child", self.policy)
            scope = replace(self.scope, authority_id=child.id)
            await graphs.reserve(db, scope, "output", "result", fingerprint="bound-payload", units=10)
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            connection.enabled = False
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await graphs.settle_output(db, scope, "result", fingerprint="different-payload",
                                           actual_bytes=4, result_digest="a" * 64)
            await graphs.settle_output(db, scope, "result", fingerprint="bound-payload",
                                       actual_bytes=4, result_digest="a" * 64)
            with self.assertRaises((PermissionError, HTTPException)):
                await self.database.authorize_scope(scope, db=db)

    async def test_oversized_output_keeps_full_reservation(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "output", "result", fingerprint="payload", units=10)
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.settle_output(db, self.root, "result", fingerprint="payload",
                                           actual_bytes=11, result_digest="a" * 64)
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.reserve(db, self.root, "output", "next", fingerprint="payload-2", units=1)

    async def test_unverifiable_actor_revision_keeps_full_reservation(self):
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "output", "result", fingerprint="payload", units=10)
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            actor.auth_version += 1
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await graphs.settle_output(db, self.root, "result", fingerprint="payload",
                                           actual_bytes=4, result_digest="a" * 64)
            row = await db.scalar(select(AgentGraphReservation))
            self.assertIsNone(row.settled_units)
            self.assertEqual(row.reserved_units, 10)

    async def test_browser_only_workspace_refused_before_runner_resolution(self):
        grant = replace(self.scope.grants[0], policy={"browser_only": True})
        scope = replace(self.root, grants=[grant])
        workspace = RunnerIdentity(runner_id="test", scope=RunnerScope(actor_id="actor", workspace_key=scope.workspace_key),
            image="test@sha256:" + "b" * 64, source_sha="c" * 40, storage_id="store", helpers_sha256="d" * 64)
        node = WorkspaceNode(id="run", label="Run", workspace=workspace, remote_inference=False,
            command=WorkspaceCommandSpec(argv=("/bin/true",), timeout_seconds=1, max_output_bytes=1024),
            outcomes=("success", "failure", "timeout", "output_limit"))
        with patch("taskonaut.workspace_operations.RunnerCapacity.resolve", new=AsyncMock()) as resolve, \
                self.assertRaisesRegex(PermissionError, "Browser-only"):
            await WorkspaceOperations(self.database).execute(scope, node, {}, "turn")
        resolve.assert_not_awaited()


class _ReadOnlyCatalogAuthority(unittest.IsolatedAsyncioTestCase):
    """One writable grant and one read-only default-all node, admitted for real."""

    fallback_model: str | None = None
    fallback_effort: str | None = None
    product_grant: ProductGrant | None = None
    output_bytes = 10

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="read-only-catalog-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        settings = authority_settings(directory, *((self.fallback_model,) if self.fallback_model else ()))
        self.database = Database(settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(ProductInferenceRequest.metadata.create_all)
        node = AgentNode(id="branch", label="Branch", outcomes=("done",), tools=(),
                          connector_tools_default=True, connector_reads_only=True,
                          fallback_model=self.fallback_model,
                          fallback_effort=self.fallback_effort,
                          selection=ModelSelection(model=settings.default_model))
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="branch",
                                          nodes=(node,),
                                          edges=(AgentEdge(id="end", source_node_id="branch",
                                                           on_outcome="done", target_node_id=None),))
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="actor", kind="gitlab", name="GitLab", credential="sealed",
                              read_only=False, policy=_gitlab_product_policy()))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model=settings.default_model, visibility="private",
                           surface="web", status="running"))
            await db.flush()
            turn = Turn(id="turn", session_id="session", actor_id="actor", model=settings.default_model, status="queued",
                        request_key="request", request_fingerprint="request", prompt=self.security.seal(""),
                        workflow_id="turn", connections='["grant"]')
            db.add(turn)
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = "turn"
            revision = AgentGraphRevision(graph_id="graph", revision=1, definition="{}", digest="a" * 64,
                                          author_id="actor")
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
            await db.flush()
            await self.database.graphs.admit(db, turn, revision, definition)
            binding, _ = await self.database.graphs.binding(db, "turn")
            self.scope = RunScope("session", "turn", "actor", settings.default_model, visibility="private",
                                  graph=binding, product_grant=self.product_grant,
                                  grants=await self.database.resolve_grants(
                                      db, "actor", ["grant"], shared_session=False, surface="web",
                                  ))
            admission = await db.get(AgentGraphAdmission, "turn")
            report = await self.database.graphs.capability_report(db, "turn")
            self.connector_operations = tuple(sorted(
                state.operation for state in report.capabilities
                if state.kind == "connector" and state.admissible
            ))
            self.policy = GraphAuthorityPolicy(
                models=tuple(item.model for item in node.model_selections()), tools=self.connector_operations,
                capability_pins=self.database.graphs.capability_pins(self.connector_operations),
                grants=("grant",), deadline=datetime.now(UTC) + timedelta(minutes=5),
                visits=32, transitions=32, model_steps=3, inference_requests=3,
                tool_calls=2, output_bytes=self.output_bytes,
            )
            root = await self.database.graphs.admit_root_authority(db, admission, self.scope, self.policy)
            self.root = replace(self.scope, authority_id=root.id)
            turn.status = "running"

    async def asyncTearDown(self):
        await self.database.engine.dispose()


class AgentFallbackAuthorityTests(_ReadOnlyCatalogAuthority):
    fallback_model = "synthetic-fallback"
    output_bytes = 1024

    async def test_standalone_retries_only_unsent_before_fallback_and_cannot_replay(self):
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                wire = json.loads(request.content)
                requests.append(wire)
                if len(requests) == 1:
                    raise httpx.ConnectError("Synthetic failure before dispatch.", request=request)
                status, body = (
                    (402, b'{"error":{"type":"invalid_request_error","code":"402"}}')
                    if len(requests) == 2 else (200, b'{"output":[{"type":"message"}]}')
                )
                return httpx.Response(status, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        transport = InferenceUsageTransport(Gateway(), route=route, settings=settings)
        body = {"model": route.model, "input": "Synthetic input", "num_retries": 0, "disable_fallbacks": True}
        async with httpx.AsyncClient(transport=transport) as client:
            for attempt in ("unsent", "first-dispatch", "replay"):
                activity = InferenceActivity(self.database, self.root, attempt, logical_identity="same-model-activity")
                with INFERENCE_ACTIVITY.set(activity):
                    if attempt == "unsent":
                        with self.assertRaises(httpx.ConnectError):
                            await client.post("http://gateway.test/v1/responses", json=body)
                        async with self.database.sessions() as db:
                            receipt = await db.scalar(select(InferenceUsage))
                            self.assertEqual(receipt.status, "not_dispatched")
                    elif attempt == "first-dispatch":
                        response = await client.post("http://gateway.test/v1/responses", json=body)
                        self.assertEqual(response.status_code, 200)
                    else:
                        with self.assertRaisesRegex(PermissionError, "already has an inference attempt"):
                            await client.post("http://gateway.test/v1/responses", json=body)
        self.assertEqual(requests, [body, body, {**body, "model": self.fallback_model}])
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(InferenceUsage).order_by(InferenceUsage.created_at))).all()
            self.assertCountEqual([(row.model, row.status) for row in rows], [
                (self.root.model, "failed"), (self.fallback_model, "completed"),
            ])
            self.assertEqual({(row.graph_node_id, row.graph_visit) for row in rows}, {("branch", self.root.graph.visit)})
            self.assertEqual(len({row.request_key for row in rows}), 2)
            self.assertNotIn("not_dispatched", {row.coverage_error for row in rows})

    async def test_fallback_alone_cannot_authorize_another_model(self):
        graphs = self.database.graphs
        for alias, reason in (
            ("not-pinned", "did not admit the fallback"),
            (self.fallback_model, "no settled rejection"),
        ):
            async with self.database.sessions.begin() as db:
                with self.assertRaisesRegex(PermissionError, reason):
                    await graphs.admit_inference(
                        db, self.root, {"model": alias}, {"model": alias},
                        fallback=FallbackAttempt(alias, "missing"), product=False, logical_identity="unproven",
                        fingerprint="wire", responses=True, request_ordinal=1,
                    )

    async def test_fallback_pair_charges_one_model_step(self):
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(json.loads(request.content))
                status, body = (
                    (503, b'{"error":{"type":"service_unavailable_error","code":"server_is_overloaded"}}')
                    if len(requests) == 1 else (200, b'{"output":[{"type":"message"}]}')
                )
                return httpx.Response(status, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        activity = InferenceActivity(self.database, self.root, "pair", logical_identity="pair")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(
                transport=InferenceUsageTransport(Gateway(), route=route, settings=settings),
            ) as client:
                response = await client.post("http://gateway.test/v1/responses", json={
                    "model": route.model, "input": "Synthetic", "num_retries": 0, "disable_fallbacks": True,
                })
                self.assertEqual(response.status_code, 200)
        self.assertEqual([item["model"] for item in requests], [route.model, self.fallback_model])
        async with self.database.sessions() as db:
            models = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "model"))).all()
            outputs = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output"))).all()
        # The rejected primary attempt and its fallback are one logical model step.
        self.assertEqual([row.identity for row in models], [hashlib.sha256(b"inference:pair").hexdigest()])
        self.assertEqual(len(outputs), 2)
        self.assertEqual(len({row.fingerprint for row in outputs}), 2)
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            await graphs.reserve(db, self.root, "model", "inference:next-1", fingerprint="next-1")
            await graphs.reserve(db, self.root, "model", "inference:next-2", fingerprint="next-2")
            with self.assertRaises(GraphBudgetExceeded) as caught:
                await graphs.reserve(db, self.root, "model", "inference:next-3", fingerprint="next-3")
        self.assertEqual(caught.exception.resource, "model_steps")


class _FallbackEffortAuthority(_ReadOnlyCatalogAuthority):
    fallback_model = "deepseek-flash"
    fallback_effort = "high"
    output_bytes = 1024

    async def check_fallback_wire(self, headers=None):
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(json.loads(request.content))
                status, body = (
                    (402, b'{"error":{"type":"invalid_request_error","code":"402"}}')
                    if len(requests) == 1 else (200, b'{"output":[{"type":"message"}]}')
                )
                return httpx.Response(status, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        transport = InferenceUsageTransport(Gateway(), route=route, settings=settings)
        body = {"model": route.model, "input": "Synthetic", "num_retries": 0, "disable_fallbacks": True,
                "reasoning": {"summary": "auto"}}
        activity = InferenceActivity(self.database, self.root, "effort", logical_identity="effort")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.post("http://gateway.test/v1/responses", json=body,
                                             headers=headers)
                self.assertEqual(response.status_code, 200)
        self.assertEqual([item["model"] for item in requests], [route.model, self.fallback_model])
        self.assertTrue(all("max_output_tokens" not in item for item in requests))
        self.assertEqual(requests[1]["reasoning"], {"summary": "auto", "effort": "high"})
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(InferenceUsage))).all()
            fallback = next(row for row in rows if row.model == self.fallback_model)
            self.assertEqual(fallback.graph_effort, "high")


class AgentFallbackEffortTests(_FallbackEffortAuthority):
    async def test_pinned_fallback_effort_reaches_admitted_wire(self):
        await self.check_fallback_wire()

    async def test_forced_choice_never_dispatches_flash_thinking_fallback(self):
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(request)
                body = b'{"error":{"type":"payment_required","code":"402"}}'
                return httpx.Response(402, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        activity = InferenceActivity(self.database, self.root, "forced", logical_identity="forced")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(transport=InferenceUsageTransport(Gateway(), route=route, settings=settings)) as client:
                with self.assertRaisesRegex(PermissionError, "tool choice"):
                    await client.post("http://gateway.test/v1/responses", json={
                        "model": route.model, "input": "Synthetic", "num_retries": 0,
                        "disable_fallbacks": True,
                        "tool_choice": {"type": "function", "name": "record_evidence"},
                    })
        self.assertEqual(len(requests), 1)

    async def test_required_tool_choice_downgrades_to_auto_for_flash_thinking_fallback(self):
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(json.loads(request.content))
                if len(requests) == 1:
                    body = b'{"error":{"type":"service_unavailable_error","code":"server_is_overloaded"}}'
                    status = 503
                else:
                    body = b'{"output":[{"type":"message"}]}'
                    status = 200
                return httpx.Response(status, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        activity = InferenceActivity(self.database, self.root, "downgrade", logical_identity="downgrade")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(transport=InferenceUsageTransport(Gateway(), route=route, settings=settings)) as client:
                response = await client.post("http://gateway.test/v1/responses", json={
                    "model": route.model, "input": "Synthetic", "num_retries": 0,
                    "disable_fallbacks": True, "tool_choice": "required",
                })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["tool_choice"], "required")
        self.assertEqual(requests[1]["model"], self.fallback_model)
        self.assertEqual(requests[1]["reasoning"], {"effort": "high"})
        self.assertEqual(requests[1]["tool_choice"], "auto")


class BrokerGraphEffortTests(_FallbackEffortAuthority):
    product_grant = ProductGrant("actor", "a" * 64)

    async def test_broker_admits_both_attempts_against_one_retained_graph(self):
        settings = self.database.settings
        settings.inference_budget = InferenceBudget.model_validate({
            "max_cost_usd": "1",
            "tariffs": [{"alias": alias, "input_usd_per_million": "1", "output_usd_per_million": "2",
                         "native": {"model": settings.route_for(alias).model,
                                    "input_tokens": window, "output_tokens": 32768}}
                        for alias, window in ((self.root.model, 128000), (self.fallback_model, 256000))],
        })
        async with self.database.engine.begin() as conn:
            sqlite = (await conn.get_raw_connection()).driver_connection
            await sqlite.create_function("hashtextextended", 2, lambda _scope, _seed: 1)
            await sqlite.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)
        config = SimpleNamespace(
            taskonaut_separate_broker=False, max_agent_iterations=0, max_concurrent_model_requests=1,
            litellm_api_base="http://gateway.test/v1", litellm_api_key="fixture",
        )
        store = SimpleNamespace(database=SimpleNamespace(check_owner=Mock()))
        broker = ProductInferenceService(self.database, config, store)
        broker.started = True
        broker.slots = SimpleNamespace(capacity=1, acquire=AsyncMock(), release_async=AsyncMock(),
                                       ownership=lambda: (1, datetime.now(UTC).isoformat()), check=Mock())
        broker._check_owner()
        store.database.check_owner.assert_called_once_with()
        broker.slots.check.assert_called_once_with()
        broker.verify_gateway_model = AsyncMock()
        self.database.product_inference = broker
        await self.check_fallback_wire({"authorization": "Bearer fixture"})
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(ProductInferenceRequest))).all()
            self.assertCountEqual([row.model for row in rows], [self.root.model, self.fallback_model])
            self.assertCountEqual([row.reserved_usd for row in rows], ["0.193536", "0.321536"])
            self.assertEqual(len({row.request_key for row in rows}), 2)
            for row in rows:
                self.assertEqual(row.authority_id, self.root.authority_id)
                self.assertEqual(row.reserved_usd, str(settings.inference_budget.reservation(row.model)))

    async def test_fallback_pair_charges_one_model_step_and_replay_stays_refused(self):
        from taskonaut.product_inference import InferenceAdmissionError

        config = SimpleNamespace(
            taskonaut_separate_broker=False, max_agent_iterations=0, max_concurrent_model_requests=1,
            litellm_api_base="http://gateway.test/v1", litellm_api_key="fixture",
        )
        store = SimpleNamespace(database=SimpleNamespace(check_owner=Mock()))
        broker = ProductInferenceService(self.database, config, store)
        broker.started = True
        broker.slots = SimpleNamespace(capacity=1, acquire=AsyncMock(), release_async=AsyncMock(),
                                       ownership=lambda: (1, datetime.now(UTC).isoformat()), check=Mock())
        broker.verify_gateway_model = AsyncMock()
        self.database.product_inference = broker
        requests = []

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(json.loads(request.content))
                status, body = (
                    (503, b'{"error":{"type":"service_unavailable_error","code":"server_is_overloaded"}}')
                    if len(requests) == 1 else (200, b'{"output":[{"type":"message"}]}')
                )
                return httpx.Response(status, headers={
                    "Content-Type": "application/json", "Content-Length": str(len(body)),
                }, stream=httpx.ByteStream(body))

        settings = self.database.settings
        route = settings.route_for(self.root.model)

        async def dispatch(identity):
            activity = InferenceActivity(self.database, self.root, identity, logical_identity="pair")
            with INFERENCE_ACTIVITY.set(activity):
                async with httpx.AsyncClient(
                    transport=InferenceUsageTransport(Gateway(), route=route, settings=settings),
                ) as client:
                    return await client.post(
                        "http://gateway.test/v1/responses",
                        json={"model": route.model, "input": "Synthetic",
                              "num_retries": 0, "disable_fallbacks": True},
                        headers={"authorization": "Bearer fixture"},
                    )

        self.assertEqual((await dispatch("pair")).status_code, 200)
        self.assertEqual([item["model"] for item in requests], [route.model, self.fallback_model])
        # The settled pair cannot be replayed into another fallback.
        with self.assertRaises(InferenceAdmissionError):
            await dispatch("replay")
        self.assertEqual(len(requests), 2)
        async with self.database.sessions() as db:
            models = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "model"))).all()
            outputs = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output"))).all()
        # The rejected primary attempt and its fallback are one logical model step.
        self.assertEqual([row.identity for row in models], [hashlib.sha256(b"inference:pair").hexdigest()])
        self.assertEqual(len(outputs), 2)
        self.assertEqual(len({row.fingerprint for row in outputs}), 2)
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            # A fallback without a settled primary rejection stays refused.
            with self.assertRaisesRegex(PermissionError, "no settled rejection"):
                await graphs.admit_inference(
                    db, self.root, {"model": settings.route_for(self.fallback_model).model},
                    {"model": self.fallback_model},
                    fallback=FallbackAttempt(self.fallback_model, "missing"),
                    logical_identity="pair", fingerprint="wire", responses=True, request_ordinal=1,
                )
            await graphs.reserve(db, self.root, "model", "inference:next-1", fingerprint="next-1")
            await graphs.reserve(db, self.root, "model", "inference:next-2", fingerprint="next-2")
            with self.assertRaises(GraphBudgetExceeded) as caught:
                await graphs.reserve(db, self.root, "model", "inference:next-3", fingerprint="next-3")
        self.assertEqual(caught.exception.resource, "model_steps")


class ReadOnlyCatalogAuthorityTests(_ReadOnlyCatalogAuthority):
    async def test_disclosed_read_only_catalog_operation_reaches_dispatch(self):
        self.assertIn("gitlab_projects", self.connector_operations)
        self.assertIn("gitlab_trivy_intake", self.connector_operations)
        body = {
            "model": self.database.settings.route_for(self.root.model).model,
            "tools": [
                *(
                    {"type": "function", "function": {
                        "name": f"gitlab_grant_{operation.removeprefix('gitlab_')}",
                    }}
                    for operation in self.connector_operations
                ),
                {"type": "function", "name": "final_result"},
            ],
        }
        values = {"request_key": "attempt-1"}
        async with self.database.sessions.begin() as db:
            result = await self.database.graphs.admit_inference(
                db, self.root, body, values, logical_identity="logical", fingerprint="request",
            )
        self.assertIsNotNone(result)
        self.assertEqual(values["graph_node_id"], "branch")

    async def test_catalog_authority_excludes_the_mutation(self):
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            _models, tools = await self.database.graphs.authority_footprint(db, admission)
            self.assertIn("gitlab_projects", tools)
            self.assertNotIn("gitlab_create_commit", tools)

    async def test_mutation_policy_cannot_be_admitted_over_a_read_only_catalog(self):
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            widened = self.policy.model_copy(update={
                "tools": ("gitlab_projects", "gitlab_create_commit"),
                "capability_pins": self.database.graphs.capability_pins(
                    ("gitlab_projects", "gitlab_create_commit"),
                ),
            })
            with self.assertRaises(PermissionError):
                await self.database.graphs.admit_root_authority(db, admission, self.scope, widened)

    async def test_bypassed_mutation_is_refused_by_the_retained_authority(self):
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await self.database.graphs.authorize_authority(
                    db, self.root, operation="gitlab_create_commit", grant_id="grant",
                )


class RemediationAdmissionGraphTests(_ReadOnlyCatalogAuthority):
    @staticmethod
    def definition(node):
        return AgentGraphDefinition(
            id="remediation", name="Remediation", entry_node_id=node.id, nodes=(node,),
            edges=tuple(AgentEdge(id=f"end-{outcome}", source_node_id=node.id,
                                  on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes),
        )

    async def test_predicate_wait_and_model_tool_are_refused(self):
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
        wait = WaitNode(
            id="wait", label="Wait", outcomes=("satisfied", "timeout", "unavailable"),
            wait=PredicateWait(operation="gitlab_remediation_admit", grant_id="grant",
                               predicate="len(item) > 0", interval_seconds=1, max_attempts=1),
            timeout_seconds=10, reason="bounded",
        )
        with self.assertRaises(HTTPException) as caught:
            self.database.graphs._validate_node_policies(
                self.definition(wait), actor, retained_draft_nodes={},
            )
        self.assertIn("predicate wait", str(caught.exception))
        agent = AgentNode(
            id="agent", label="Agent", outcomes=("done",),
            selection=ModelSelection(model=self.database.settings.default_model),
            tools=(ConnectorToolRef(operation="gitlab_remediation_admit", grant_id="grant"),),
        )
        with self.assertRaises(HTTPException) as caught:
            self.database.graphs._validate_node_policies(
                self.definition(agent), actor, retained_draft_nodes={},
            )
        self.assertIn("model tool", str(caught.exception))


class _DefaultAllWireAuthority(unittest.IsolatedAsyncioTestCase):
    """One default-all node over a writable, a read-only and an unretained grant."""

    WRITABLE = "a1b2c3d4"
    READ_ONLY = "e5f6a7b8"
    FOREIGN = "c9d0e1f2"

    def graph_node(self, settings):
        return AgentNode(id="research", label="Research", outcomes=("reported",),
                         connector_tools_default=True,
                         selection=ModelSelection(model=settings.default_model))

    def retained_grants(self):
        return (self.WRITABLE, self.READ_ONLY)

    def retained_tools(self):
        return ("gitlab_projects", "gitlab_create_commit")

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="wire-admission-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        settings = authority_settings(directory)
        self.database = Database(settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(ProductInferenceRequest.metadata.create_all)
        node = self.graph_node(settings)
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="research",
                                          nodes=(node,),
                                          edges=(AgentEdge(id="end", source_node_id="research",
                                                           on_outcome="reported", target_node_id=None),))
        selected = [self.WRITABLE, self.READ_ONLY, self.FOREIGN]
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            for grant_id, read_only in ((self.WRITABLE, False), (self.READ_ONLY, True), (self.FOREIGN, False)):
                db.add(Connection(id=grant_id, owner_id="actor", kind="gitlab", name="GitLab",
                                  credential="sealed", read_only=read_only,
                                  policy=_gitlab_product_policy(
                                      grant_id, ("gitlab_projects",) if read_only else (),
                                  )))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model=settings.default_model, visibility="private",
                           surface="web", status="running"))
            await db.flush()
            turn = Turn(id="turn", session_id="session", actor_id="actor", model=settings.default_model,
                        status="queued", request_key="request", request_fingerprint="request",
                        prompt=self.security.seal(""), workflow_id="turn",
                        connections=json.dumps(selected))
            db.add(turn)
            await db.flush()
            (await db.get(Session, "session")).active_turn = "turn"
            revision = AgentGraphRevision(graph_id="graph", revision=1, definition="{}", digest="a" * 64,
                                          author_id="actor")
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
            await db.flush()
            await self.database.graphs.admit(db, turn, revision, definition)
            binding, _ = await self.database.graphs.binding(db, "turn")
            grants = await self.database.resolve_grants(db, "actor", selected, shared_session=False, surface="web")
            self.scope = RunScope("session", "turn", "actor", settings.default_model, visibility="private",
                                  graph=binding, grants=grants)
            admission = await db.get(AgentGraphAdmission, "turn")
            self.policy = GraphAuthorityPolicy(
                models=(settings.default_model,),
                tools=self.retained_tools(),
                capability_pins=self.database.graphs.capability_pins(self.retained_tools()),
                grants=self.retained_grants(),
                deadline=datetime.now(UTC) + timedelta(minutes=5),
                visits=32, transitions=32, model_steps=3, inference_requests=3,
                tool_calls=2, output_bytes=10,
            )
            root = await self.database.graphs.admit_root_authority(db, admission, self.scope, self.policy)
            self.root = replace(self.scope, authority_id=root.id)
            turn.status = "running"

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    def wire(self, grant_id: str, operation: str) -> dict:
        return {"type": "function", "function": {"name": f"gitlab_{grant_id}_{operation}"}}

    async def admit(self, tools: list[dict], *, scope: RunScope | None = None) -> tuple | None:
        body = {"model": self.database.settings.route_for(self.root.model).model, "tools": tools}
        self.values = {"request_key": "attempt-1"}
        async with self.database.sessions.begin() as db:
            return await self.database.graphs.admit_inference(
                db, scope or self.root, body, self.values,
                logical_identity="logical", fingerprint="request",
            )

    async def assert_no_dispatch(self) -> None:
        async with self.database.sessions() as db:
            self.assertEqual((await db.scalars(select(AgentGraphReservation))).all(), [])


class PhysicalRequestLimitTests(_DefaultAllWireAuthority):
    def graph_node(self, settings):
        node = super().graph_node(settings)
        return node.model_copy(update={"limits": node.limits.model_copy(update={"inference_requests": 16})})

    async def test_inference_retry_rechecks_live_grants_before_reusing_a_step(self):
        await self.admit([])
        async with self.database.sessions.begin() as db:
            (await db.get(Connection, self.WRITABLE)).revision += 1
        with self.assertRaisesRegex(PermissionError, "Connection access changed"):
            await self.admit([])

    async def test_inference_rechecks_grant_after_counting_attempts(self):
        graphs = self.database.graphs
        counts = graphs.inference_request_counts

        async def revoke_during_count(db, *args, **kwargs):
            result = await counts(db, *args, **kwargs)
            (await db.get(Connection, self.WRITABLE)).revision += 1
            await db.flush()
            return result

        with (patch.object(graphs, "inference_request_counts", side_effect=revoke_during_count),
              self.assertRaisesRegex(PermissionError, "Connection access changed")):
            await self.admit([])
        await self.assert_no_dispatch()

    async def test_node_limit_is_attributed_with_other_graph_requests(self):
        async with self.database.sessions.begin() as db:
            for index in range(17):
                db.add(InferenceUsage(
                    id=str(index), request_key=str(index), session_id="session", turn_id="turn",
                    actor_id="actor", model=self.scope.model, provider_scope="test",
                    created_at=datetime.now(UTC).isoformat(), status="completed",
                    graph_run_id="turn", graph_node_id="research" if index < 16 else "other",
                ))
                db.add(ProductInferenceRequest(
                    id=str(index), request_key=str(index), logical_key=str(index), session_id="session",
                    turn_id="turn", actor_id="actor", authority_version="v1", model=self.scope.model,
                    gateway_scope="test", key_hash="test", status="completed",
                    created_at=datetime.now(UTC).isoformat(), owner_pid=1,
                    owner_started=datetime.now(UTC).isoformat(),
                ))
        for product in (False, True):
            with self.subTest(product=product):
                async with self.database.sessions.begin() as db:
                    with self.assertRaises(GraphBudgetExceeded) as caught:
                        await self.database.graphs.admit_inference(
                            db, self.scope, {"model": self.database.settings.route_for(self.scope.model).model},
                            {"request_key": "next"}, product=product,
                        )
                    self.assertEqual(caught.exception.resource, "node_inference_requests")


class ResponsesStreamHoldTests(_ReadOnlyCatalogAuthority):
    output_bytes = 5 * MAX_OUTPUT_HOLD

    async def test_conflicting_metered_terminals_preserve_priced_interrupted_receipt(self):
        complete = {
            "type": "response.completed",
            "response": {"status": "completed", "usage": {"cost": "0.25"}},
        }
        failed = {"type": "response.failed", "response": {"status": "failed"}}
        settings = self.database.settings
        route = settings.route_for(self.root.model)
        body = {"model": route.model, "input": "Synthetic input", "stream": True}
        for index, events in enumerate(((failed, complete), (complete, failed))):
            with self.subTest(first=events[0]["type"]):
                content = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)

                async def gateway(_request, content=content):
                    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                          stream=httpx.ByteStream(content))

                transport = InferenceUsageTransport(httpx.MockTransport(gateway), route=route, settings=settings)
                activity = InferenceActivity(self.database, self.root, f"conflict-{index}",
                                             logical_identity=f"conflict-{index}")
                with INFERENCE_ACTIVITY.set(activity):
                    async with httpx.AsyncClient(transport=transport) as client:
                        with self.assertRaisesRegex(RuntimeError, "without a completed response"):
                            await client.post("http://gateway.test/v1/responses", json=body)
                async with self.database.sessions() as db:
                    receipt = await db.get(InferenceUsage, activity.latest.values["id"])
                    self.assertEqual(receipt.status, "interrupted")
                    self.assertEqual(receipt.coverage_error, "inconsistent_response_terminal")
                    self.assertEqual((receipt.cost_usd, receipt.cost_status, receipt.cost_source),
                                     ("0.25", "actual", "response_usage"))

    async def test_stream_above_tool_limit_settles_without_widening_retained_authority(self):
        frame = b'data: {"type":"response.reasoning_summary_text.delta","delta":"example"}\n\n'
        block = frame * 256
        repeats = MAX_OUTPUT_HOLD // len(block) + 1
        terminal = (
            b'data: {"type":"response.completed","response":'
            b'{"status":"completed","usage":{"input_tokens":19,"output_tokens":8192}}}\n\n'
        )
        content = block * repeats + terminal

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(repeats):
                    yield block
                yield terminal

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        body = {"model": route.model, "input": "Synthetic input", "stream": True, "max_output_tokens": 8192}
        transport = InferenceUsageTransport(Gateway(), route=route, settings=settings)
        activity = InferenceActivity(self.database, self.root, "stream", logical_identity="stream")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.post("http://gateway.test/v1/responses", json=body)
        self.assertEqual(response.content, content)

        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            receipt = await db.scalar(select(InferenceUsage))
            self.assertEqual((receipt.status, receipt.output_tokens), ("completed", 8192))
            reservation = await db.scalar(select(AgentGraphReservation).where(AgentGraphReservation.kind == "output"))
            self.assertEqual(reservation.reserved_units, 4 * 1024 * 1024)
            self.assertEqual(reservation.settled_units, len(content))
            self.assertEqual(reservation.result_digest, hashlib.sha256(content).hexdigest())
            self.assertEqual(await graphs.output_allowance(db, self.root), MAX_OUTPUT_HOLD)
            plain = await graphs.admit_inference(
                db, self.root, {**body, "stream": False}, {"request_key": "plain"},
                product=False, logical_identity="plain", fingerprint="plain", responses=True,
            )
            self.assertEqual(plain[2], MAX_OUTPUT_HOLD)
            bounded = await graphs.admit_inference(
                db, self.root, body, {"request_key": "bounded"},
                product=False, logical_identity="bounded", fingerprint="bounded", responses=True,
            )
            self.assertEqual(bounded[2], self.output_bytes - len(content) - MAX_OUTPUT_HOLD)


class ResponsesStreamGrowthTests(_ReadOnlyCatalogAuthority):
    output_bytes = 8 * MAX_OUTPUT_HOLD
    frame = b'data: {"type":"response.reasoning_summary_text.delta","delta":"example"}\n\n'
    block = frame * 256
    terminal = (
        b'data: {"type":"response.completed","response":'
        b'{"status":"completed","usage":{"input_tokens":19,"output_tokens":8192}}}\n\n'
    )
    repeats = (4 * 1024 * 1024) // len(block) + 2

    def content(self):
        return self.block * self.repeats + self.terminal

    def transport(self):
        content = self.content()
        block, repeats, terminal = self.block, self.repeats, self.terminal

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(repeats):
                    yield block
                yield terminal

        class Gateway(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=Stream(),
                )

        settings = self.database.settings
        route = settings.route_for(self.root.model)
        body = {"model": route.model, "input": "Synthetic input", "stream": True, "max_output_tokens": 8192}
        return (
            InferenceUsageTransport(Gateway(), route=route, settings=settings),
            body,
            content,
        )

    async def test_stream_grows_unsettled_hold_past_initial_4mib(self):
        transport, body, content = self.transport()
        activity = InferenceActivity(self.database, self.root, "growth", logical_identity="growth")
        with INFERENCE_ACTIVITY.set(activity):
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.post("http://gateway.test/v1/responses", json=body)
        self.assertGreater(len(content), 4 * 1024 * 1024)
        self.assertEqual(response.content, content)
        graphs = self.database.graphs
        async with self.database.sessions.begin() as db:
            receipt = await db.scalar(select(InferenceUsage))
            reservation = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output",
            ))
            self.assertEqual((receipt.status, receipt.output_tokens), ("completed", 8192))
            self.assertEqual(reservation.settled_units, len(content))
            self.assertEqual(reservation.result_digest, hashlib.sha256(content).hexdigest())
            self.assertGreater(reservation.reserved_units, 4 * 1024 * 1024)
            self.assertGreaterEqual(reservation.reserved_units, len(content))
            self.assertLess(reservation.reserved_units, self.output_bytes)
            self.assertEqual(
                await graphs.output_allowance(db, self.root, max_bytes=self.output_bytes),
                self.output_bytes - len(content),
            )

    async def test_stream_growth_refuses_insufficient_child_allowance_without_bypass(self):
        graphs = self.database.graphs
        limit = 4 * 1024 * 1024 + 1024
        async with self.database.sessions.begin() as db:
            child = await graphs.narrow_authority(
                db, self.root, "growth-limit",
                self.policy.model_copy(update={"output_bytes": limit}),
            )
        scope = replace(self.root, authority_id=child.id)
        transport, body, content = self.transport()
        activity = InferenceActivity(self.database, scope, "growth-limit", logical_identity="growth-limit")
        token = INFERENCE_ACTIVITY.set(activity)
        delivered = bytearray()
        try:
            request = httpx.Request("POST", "http://gateway.test/v1/responses", json=body)
            response = await transport.handle_async_request(request)
            try:
                with self.assertRaises(GraphBudgetExceeded):
                    async for chunk in response.aiter_raw():
                        delivered.extend(chunk)
            finally:
                await response.aclose()
        finally:
            INFERENCE_ACTIVITY.reset(token)
        expected = self.block * (limit // len(self.block))
        self.assertGreater(len(content), len(expected))
        self.assertEqual(bytes(delivered), expected)
        async with self.database.sessions() as db:
            reservation = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output",
            ))
            self.assertEqual(reservation.reserved_units, 4 * 1024 * 1024)
            self.assertEqual(reservation.settled_units, len(expected))
            self.assertEqual(reservation.result_digest, hashlib.sha256(expected).hexdigest())


class DefaultAllWireAuthorityTests(_DefaultAllWireAuthority):
    async def test_disclosed_default_all_read_reaches_dispatch(self):
        result = await self.admit([self.wire(self.WRITABLE, "projects"), {"type": "function", "name": "final_result"}])
        self.assertIsNotNone(result)
        self.assertEqual(self.values["graph_node_id"], "research")
        async with self.database.sessions() as db:
            kinds = sorted(row.kind for row in (await db.scalars(select(AgentGraphReservation))).all())
        self.assertEqual(kinds, ["model", "output"])

    async def test_retained_write_reaches_dispatch_on_its_writable_grant(self):
        self.assertIsNotNone(await self.admit([self.wire(self.WRITABLE, "create_commit")]))

    async def test_write_scoped_to_the_read_only_grant_is_refused_before_dispatch(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.READ_ONLY, "create_commit")])
        await self.assert_no_dispatch()

    async def test_one_grants_exclusion_survives_another_grants_authority(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.READ_ONLY, "projects")])
        await self.assert_no_dispatch()
        from app.capabilities import descriptor_for

        descriptor = descriptor_for("gitlab_projects")
        definition = ToolDefinition(
            name=f"gitlab_{self.READ_ONLY}_projects",
            parameters_json_schema=descriptor.schema.model_json_schema(),
            metadata={"taskonaut_connection": {
                "operation": "gitlab_projects", "grant_id": self.READ_ONLY,
                "schema_name": descriptor.schema.__name__,
            }},
        )
        async with self.database.sessions() as db:
            await self.database.authorize_scope(self.root, db=db)
            with self.assertRaises(PermissionError):
                await self.database.graphs.authorize_authority(
                    db, self.root, operation="gitlab_projects", grant_id=self.READ_ONLY,
                    tool_definition=definition,
                )

    async def test_explicit_subset_accepts_only_the_declared_operation_on_its_grant(self):
        node = AgentNode(id="restricted", label="Restricted", outcomes=("done",),
                         selection=ModelSelection(model=self.root.model),
                         tools=(ConnectorToolRef(operation="gitlab_projects", grant_id=self.WRITABLE),))
        self.assertTrue(permits_wire_tool(node, self.root, self.policy, f"gitlab_{self.WRITABLE}_projects"))
        self.assertFalse(permits_wire_tool(node, self.root, self.policy, f"gitlab_{self.READ_ONLY}_projects"))
        self.assertFalse(permits_wire_tool(node, self.root, self.policy, f"gitlab_{self.WRITABLE}_create_commit"))

    async def test_pinned_node_denies_eligible_sibling_at_offer_and_dispatch(self):
        node = AgentNode(id="restricted", label="Restricted", outcomes=("done",),
                         selection=ModelSelection(model=self.root.model),
                         tools=(ConnectorToolRef(operation="gitlab_projects", grant_id=self.WRITABLE),))
        policy = self.policy.model_copy(update={"grants": (self.WRITABLE, self.FOREIGN)})
        for grant, expected in ((self.WRITABLE, True), (self.FOREIGN, False)):
            name = f"gitlab_{grant}_projects"
            tool = ToolDefinition(name=name, parameters_json_schema={"type": "object", "properties": {}},
                                  metadata={"taskonaut_connection": {
                                      "operation": "gitlab_projects", "grant_id": grant,
                                  }})
            self.assertEqual(permits_wire_tool(node, self.root, policy, name), expected)
            self.assertEqual(permits(node, self.root, tool), expected)
        unpinned = node.model_copy(update={"tools": (ConnectorToolRef(operation="gitlab_projects"),)})
        self.assertFalse(permits_wire_tool(unpinned, self.root, policy, f"gitlab_{self.WRITABLE}_projects"))

    async def test_unretained_grant_is_refused_before_dispatch(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.FOREIGN, "projects")])
        await self.assert_no_dispatch()

    async def test_unretained_operation_is_refused_before_dispatch(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.WRITABLE, "merge_requests")])
        await self.assert_no_dispatch()

    async def test_runaway_prefix_is_not_a_connector_name(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([{"type": "function", "name": "gitlab_a1b2c3d4"}])
        await self.assert_no_dispatch()

    async def test_catalog_drift_after_admission_is_refused_before_dispatch(self):
        from app import connectors
        from app.capabilities import CapabilityDescriptor, descriptor_for

        current = descriptor_for("gitlab_projects")
        altered = CapabilityDescriptor(
            current.provider, current.write, current.schema, current.description,
            operation=current.operation, max_bytes=current.max_bytes + 1, remote_inference=False,
        )
        self.assertNotEqual(altered.authority_digest(), current.authority_digest())
        with patch.dict(connectors.TOOLS, {"gitlab_projects": altered}), self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.WRITABLE, "projects")])
        await self.assert_no_dispatch()

    async def test_default_all_without_retained_authority_is_refused(self):
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.WRITABLE, "projects")],
                             scope=replace(self.scope, authority_id=None))
        await self.assert_no_dispatch()


class PinnedAgentAuthorityTests(_DefaultAllWireAuthority):
    def graph_node(self, settings):
        return AgentNode(
            id="research", label="Research", outcomes=("reported",),
            selection=ModelSelection(model=settings.default_model),
            tools=(ConnectorToolRef(operation="gitlab_projects", grant_id=self.WRITABLE, required=True),),
        )

    def retained_grants(self):
        return (self.WRITABLE, self.FOREIGN)

    def retained_tools(self):
        return ("gitlab_projects",)

    def definition(self, grant):
        from app.capabilities import descriptor_for

        descriptor = descriptor_for("gitlab_projects")
        return ToolDefinition(
            name=f"gitlab_{grant}_projects", parameters_json_schema=descriptor.schema.model_json_schema(),
            metadata={"taskonaut_connection": {
                "operation": "gitlab_projects", "grant_id": grant, "schema_name": descriptor.schema.__name__,
            }},
        )

    async def authorize_dispatch(self, grant):
        async with self.database.sessions() as db:
            await self.database.authorize_scope(self.root, db=db)
            return await self.database.graphs.authorize_authority(
                db, self.root, operation="gitlab_projects", grant_id=grant,
                tool_definition=self.definition(grant),
            )

    async def test_retained_pinned_binding_survives_reload_and_rejects_sibling(self):
        self.assertIsNotNone(await self.admit([self.wire(self.WRITABLE, "projects")]))
        with self.assertRaisesRegex(PermissionError, "wire"):
            await self.admit([self.wire(self.FOREIGN, "projects")])
        self.assertEqual(await self.authorize_dispatch(self.WRITABLE), self.policy)
        with self.assertRaises(PermissionError):
            await self.authorize_dispatch(self.FOREIGN)
        # A fresh session reloads the persisted manifest and authority, not the authored node object.
        self.assertEqual(await self.authorize_dispatch(self.WRITABLE), self.policy)

    async def test_revoked_or_replaced_grant_cannot_dispatch(self):
        self.assertEqual(await self.authorize_dispatch(self.WRITABLE), self.policy)
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, self.WRITABLE)
            connection.revision += 1
        with self.assertRaises((PermissionError, HTTPException)):
            await self.authorize_dispatch(self.WRITABLE)
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, self.WRITABLE)
            connection.revision -= 1
            connection.enabled = False
        with self.assertRaises((PermissionError, HTTPException)):
            await self.authorize_dispatch(self.WRITABLE)

    async def test_pair_bindings_are_explicit_and_unpinned_mixing_is_rejected(self):
        node = self.graph_node(self.database.settings)
        a = ConnectorToolRef(operation="gitlab_projects", grant_id=self.WRITABLE)
        b = ConnectorToolRef(operation="gitlab_projects", grant_id=self.FOREIGN)
        both = AgentNode.model_validate({**node.model_dump(), "tools": [a.model_dump(), b.model_dump()]})
        for grant in (self.WRITABLE, self.FOREIGN):
            self.assertTrue(permits_wire_tool(both, self.root, self.policy, f"gitlab_{grant}_projects"))
            self.assertTrue(permits(both, self.root, self.definition(grant)))
        with self.assertRaises(ValidationError):
            AgentNode.model_validate({**node.model_dump(), "tools": [
                a.model_dump(), ConnectorToolRef(operation="gitlab_projects").model_dump(),
            ]})


class PairedAgentAuthorityTests(_DefaultAllWireAuthority):
    retained_grants = PinnedAgentAuthorityTests.retained_grants
    retained_tools = PinnedAgentAuthorityTests.retained_tools
    definition = PinnedAgentAuthorityTests.definition
    authorize_dispatch = PinnedAgentAuthorityTests.authorize_dispatch

    def graph_node(self, settings):
        return AgentNode(
            id="research", label="Research", outcomes=("reported",),
            selection=ModelSelection(model=settings.default_model),
            tools=(
                ConnectorToolRef(operation="gitlab_projects", grant_id=self.WRITABLE, required=True),
                ConnectorToolRef(operation="gitlab_projects", grant_id=self.FOREIGN, required=True),
            ),
        )

    async def test_both_authored_pairs_survive_retained_dispatch(self):
        self.assertIsNotNone(await self.admit([
            self.wire(self.WRITABLE, "projects"), self.wire(self.FOREIGN, "projects"),
        ]))
        for grant in (self.WRITABLE, self.FOREIGN):
            self.assertEqual(await self.authorize_dispatch(grant), self.policy)


class DynamicAndUnpinnedAuthorityTests(_DefaultAllWireAuthority):
    retained_grants = PinnedAgentAuthorityTests.retained_grants
    definition = PinnedAgentAuthorityTests.definition
    authorize_dispatch = PinnedAgentAuthorityTests.authorize_dispatch

    async def test_dynamic_catalog_admits_each_selected_permitted_grant(self):
        self.assertIsNotNone(await self.admit([
            self.wire(self.WRITABLE, "projects"), self.wire(self.FOREIGN, "projects"),
        ]))
        for grant in (self.WRITABLE, self.FOREIGN):
            self.assertEqual(await self.authorize_dispatch(grant), self.policy)
        with self.assertRaises(PermissionError):
            await self.authorize_dispatch(self.READ_ONLY)


class UnpinnedAgentAuthorityTests(_DefaultAllWireAuthority):
    retained_grants = PinnedAgentAuthorityTests.retained_grants
    retained_tools = PinnedAgentAuthorityTests.retained_tools
    definition = PinnedAgentAuthorityTests.definition
    authorize_dispatch = PinnedAgentAuthorityTests.authorize_dispatch

    def graph_node(self, settings):
        return AgentNode(
            id="research", label="Research", outcomes=("reported",),
            selection=ModelSelection(model=settings.default_model),
            tools=(ConnectorToolRef(operation="gitlab_projects"),),
        )

    async def test_ambiguous_unpinned_policy_never_broadens(self):
        # A historical unpinned policy has no per-grant consent when ambiguous.
        for grant in (self.WRITABLE, self.FOREIGN):
            with self.assertRaisesRegex(PermissionError, "wire"):
                await self.admit([self.wire(grant, "projects")])
            with self.assertRaises(PermissionError):
                await self.authorize_dispatch(grant)
