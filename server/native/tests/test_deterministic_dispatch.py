"""Deterministic and condition node execution without agent iterator."""

import hashlib
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    ConditionNode,
    DeterministicNode,
    InputBinding,
    LiteralBinding,
    NodeResult,
    ReferenceBinding,
    WorkspaceCommandSpec,
    WorkspaceNode,
    content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_predicates import PredicateMissing, evaluate_predicate
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import Grant, RunScope
from taskonaut.models import Base, Turn, User
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope


class PredicateEvaluationTests(unittest.TestCase):
    def test_workspace_command_bounds(self):
        from pydantic import ValidationError

        base = {"argv": ("true",), "timeout_seconds": 10, "max_output_bytes": 100}
        for change in ({"cwd": "../escape"}, {"cwd": "/absolute"}, {"cwd": "a//b"},
                       {"timeout_seconds": True}, {"timeout_seconds": 901},
                       {"max_output_bytes": 65537}, {"argv": ("bad\x00arg",)}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                WorkspaceCommandSpec(**(base | change))
        self.assertEqual(WorkspaceCommandSpec(**(base | {"max_output_bytes": 65536})).max_output_bytes, 65536)

    def test_comparisons_and_boolean_logic(self):
        self.assertTrue(evaluate_predicate("len(projects) > 0", {"projects": ["p1", "p2"]}))
        self.assertFalse(evaluate_predicate("len(projects) > 0", {"projects": []}))
        self.assertTrue(evaluate_predicate("status == 'success' and count >= 5", {"status": "success", "count": 5}))
        self.assertFalse(evaluate_predicate("status == 'success' and count >= 5", {"status": "failed", "count": 5}))
        self.assertTrue(evaluate_predicate("not is_error", {"is_error": False}))

    def test_unauthorized_ast_syntax_is_rejected(self):
        with self.assertRaises(ValueError):
            evaluate_predicate("__import__('os').system('ls')", {})

    def test_unknown_variable_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "Unknown variable 'missing'"):
            evaluate_predicate("missing == 1", {})


class DeterministicExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.security = SimpleNamespace(
            seal=lambda s: "sealed:" + (s if isinstance(s, str) else s.decode()),
            unseal=lambda s: (s if isinstance(s, str) else s.decode()).removeprefix("sealed:").encode(),
        )
        self.database = SimpleNamespace(
            sessions=self.sessions,
            security=self.security,
            authorize_scope=AsyncMock(),
            _authorize_scope=AsyncMock(return_value=([], None, None)),
        )
        self.graphs = AgentGraphs(self.database)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_workspace_dispatch_and_receipt_mapping(self):
        import sys
        from unittest.mock import patch

        from pydantic_ai.workspaces import WorkspaceUnavailableError

        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test")
        identity = RunnerIdentity(
            runner_id="runner", scope=RunnerScope(actor_id="actor", workspace_key=scope.workspace_key),
            image="runner@sha256:" + "a" * 64, source_sha="b" * 40,
            storage_id="store", helpers_sha256="c" * 64,
        )
        node = WorkspaceNode(
            id="cmd", label="Command", workspace=identity, remote_inference=False,
            command=WorkspaceCommandSpec(argv=("printf", "hello"), timeout_seconds=10, max_output_bytes=1000),
            inputs={"stdin": LiteralBinding(value="input")}, outputs=("stdout",),
            outcomes=("success", "failure", "timeout", "output_limit"),
        )
        from pydantic import ValidationError

        for changes in ({"operation": "shell"}, {"remote_inference": True},
                        {"inputs": {"env": LiteralBinding(value="secret")}},
                        {"inputs": {"stdin": LiteralBinding(value="é" * 32769)}},
                        {"inputs": {"stdin": LiteralBinding(value=1)}},
                        {"failure_outcome": "success"},
                        {"command": {"argv": ["true"], "timeout_seconds": 900, "max_output_bytes": 1}}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                WorkspaceNode.model_validate(node.model_dump() | changes)
        omitted = node.model_dump(exclude={"remote_inference"})
        with self.assertRaises(ValidationError):
            WorkspaceNode.model_validate(omitted)
        manifest = AgentGraphDefinition(
            id="workspace-graph", name="Workspace", entry_node_id="cmd", nodes=(node,),
            edges=tuple(AgentEdge(id=f"e{i}", source_node_id="cmd", on_outcome=outcome, target_node_id=None)
                        for i, outcome in enumerate(node.outcomes)),
        )
        from taskonaut.runner_contracts import RunnerBinding

        configured = RunnerBinding(**identity.model_dump(), shell_url="http://shell.internal", desktop_url=None)
        self.database.settings = SimpleNamespace(runner_bindings=[configured], runner_capacity=[])
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn", request_fingerprint="f", prompt=self.security.seal("run"), model="test", status="running", workflow_id="workflow"))
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id=manifest.id, revision=1,
                revision_digest="a" * 64, manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes), deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="cmd", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="cmd", started_at=datetime.now(UTC).isoformat()))
        async with self.sessions() as db:
            scope.graph, _ = await self.graphs.binding(db, "turn")
        receipt = {"exit_code": 0, "stdout": "hello", "stderr": "", "timed_out": False, "output_limited": False}
        execute = AsyncMock(return_value=receipt)
        module = SimpleNamespace(WorkspaceOperations=lambda db: SimpleNamespace(execute=execute))
        with patch.dict(sys.modules, {"taskonaut.workspace_operations": module}):
            result = await self.graphs.execute_deterministic(scope, "turn")
            self.assertEqual((result.outcome, result.data["stdout"]), ("success", "hello"))
            self.assertEqual(execute.await_args.args[2:], ({"stdin": "input"}, "turn"))
            await self.graphs.recover_deterministic(scope, "turn")
            self.assertTrue(execute.await_args.kwargs["recover"])
            execute.side_effect = RuntimeError("unknown outcome")
            with self.assertRaisesRegex(RuntimeError, "unknown outcome"):
                await self.graphs.recover_deterministic(scope, "turn")
            execute.side_effect = None
            with patch.object(self.graphs, "remaining_seconds", AsyncMock(return_value=9)):
                self.assertEqual((await self.graphs.recover_deterministic(scope, "turn")).outcome, "success")
                with self.assertRaises(PermissionError):
                    await self.graphs.execute_deterministic(scope, "turn")
            self.database.settings.runner_bindings = [configured.model_copy(update={"source_sha": "f" * 40})]
            with self.assertRaises(PermissionError):
                await self.graphs.execute_deterministic(scope, "turn")
            self.database.settings.runner_bindings = []
            with self.assertRaises(WorkspaceUnavailableError):
                await self.graphs.execute_deterministic(scope, "turn")
            self.assertEqual(execute.await_count, 4)
        for changes, outcome in (({"exit_code": 3}, "failure"), ({"exit_code": None, "timed_out": True}, "timeout"),
                                 ({"exit_code": None, "output_limited": True}, "output_limit")):
            self.assertEqual(self.graphs.workspace_result(node, {**receipt, **changes}).outcome, outcome)

    async def test_condition_node_evaluates_inputs_from_previous_visit(self):
        manifest = AgentGraphDefinition(
            id="cond-graph",
            name="Condition Graph",
            entry_node_id="fetch",
            nodes=(
                DeterministicNode(
                    id="fetch",
                    label="Fetch",
                    operation="gitlab_projects",
                    grant_id="grant1", success_outcome="done",
                    outputs=("items",),
                    outcomes=("done",),
                ),
                ConditionNode(
                    id="check",
                    label="Check",
                    predicate="len(projects) > 0",
                    inputs={"projects": ReferenceBinding(node_id="fetch", field="items")},
                    outcomes=("valid", "empty", "missing", "error"), true_outcome="valid", false_outcome="empty",
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="fetch", on_outcome="done", target_node_id="check"),
                AgentEdge(id="e2", source_node_id="check", on_outcome="valid", target_node_id=None),
                AgentEdge(id="e3", source_node_id="check", on_outcome="empty", target_node_id=None),
                AgentEdge(id="e4", source_node_id="check", on_outcome="missing", target_node_id=None),
                AgentEdge(id="e5", source_node_id="check", on_outcome="error", target_node_id=None),
            ),
        )
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("fixture"), model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="cond-graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="check", visit=2, transitions=1, state="active"))
            # Visit 1 was fetch, outputting items=['p1']
            res = NodeResult(outcome="done", summary="Fetched", data={"items": ["p1", "p2"]})
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=1, node_id="fetch", started_at=datetime.now(UTC).isoformat(),
                output=self.security.seal(res.model_dump_json()), output_digest=content_digest(res),
            ))
            # Visit 2 is check
            db.add(AgentGraphVisit(turn_id="turn", ordinal=2, node_id="check", started_at=datetime.now(UTC).isoformat()))

        async with self.sessions() as db:
            binding, node = await self.graphs.binding(db, "turn")
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            grants=[], graph=binding,
        )
        result = await self.graphs.execute_condition(scope, "turn")
        self.assertEqual(result.outcome, "valid")
        self.assertEqual(result.data, {"result": True})
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.output_digest = "bad"
        with self.assertRaisesRegex(PermissionError, "integrity"):
            await self.graphs.execute_condition(scope, "turn")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.graphs.resolve_inputs(node, {}, "prompt", manifest)
        bad = node.model_copy(update={"inputs": {"x": ReferenceBinding(node_id="fetch", field="secret")}})
        with self.assertRaisesRegex(ValueError, "Undeclared"):
            self.graphs.resolve_inputs(bad, {"fetch": {"secret": 1}}, "prompt", manifest)
        bad = node.model_copy(update={"inputs": {"x": InputBinding(key="unknown")}})
        with self.assertRaises(PredicateMissing):
            self.graphs.resolve_inputs(bad, {}, "prompt", manifest)

    async def test_input_resolution_combines_literals_and_prompt(self):
        manifest = AgentGraphDefinition(
            id="input-graph",
            name="Input Graph",
            entry_node_id="cond",
            nodes=(
                ConditionNode(
                    id="cond",
                    label="Cond",
                    predicate="q == 'run' and threshold == 10",
                    inputs={
                        "q": InputBinding(key="prompt"),
                        "returned": InputBinding(key="taskonaut.review_return"),
                        "threshold": LiteralBinding(value=10),
                        "revision": LiteralBinding(value="head"),
                    },
                    outputs=("result", "threshold", "revision", "returned"),
                    outcomes=("true", "false", "missing", "error"),
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="cond", on_outcome="true", target_node_id=None),
                AgentEdge(id="e2", source_node_id="cond", on_outcome="false", target_node_id=None),
                AgentEdge(id="e3", source_node_id="cond", on_outcome="missing", target_node_id=None),
                AgentEdge(id="e4", source_node_id="cond", on_outcome="error", target_node_id=None),
            ),
        )
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("run"), model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="input-graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="cond", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="cond", started_at=datetime.now(UTC).isoformat()))

        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, "turn")
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            grants=[], graph=binding,
        )
        result = await self.graphs.execute_condition(scope, "turn")
        self.assertEqual(result.outcome, "true")
        self.assertEqual(result.data, {"result": True, "threshold": 10, "revision": "head", "returned": False})
        for child in (True, False):
            for field in ("q", "unbound"):
                invalid = _node.model_copy(update={"outputs": (field,)})
                with self.assertRaisesRegex(ValueError, "matching explicit input"):
                    self.graphs._condition_exports(invalid, manifest, child=child)
        mapped = _node.model_copy(update={
            "inputs": {"project": InputBinding(key="project_id")}, "outputs": ("project",),
        })
        with self.assertRaisesRegex(ValueError, "matching explicit input"):
            self.graphs._condition_exports(mapped, manifest, child=False)
        self.assertEqual(self.graphs._condition_exports(mapped, manifest, child=True), ("project",))
        from unittest.mock import patch

        from taskonaut.agent_graph_predicates import PredicateError, PredicateMissing

        with patch.object(self.graphs, "resolve_node_inputs", return_value={"q": "run", "threshold": 10, "revision": []}):
            refused = await self.graphs.execute_condition(scope, "turn")
            self.assertEqual(refused.outcome, "error")
            self.assertNotIn("threshold", refused.data)

        for value, expected in ((False, "false"), (PredicateMissing("missing"), "missing"), (PredicateError("invalid"), "error")):
            with patch("taskonaut.agent_graph_predicates.evaluate_predicate") as evaluate:
                if isinstance(value, Exception):
                    evaluate.side_effect = value
                else:
                    evaluate.return_value = value
                refused = await self.graphs.execute_condition(scope, "turn")
                self.assertEqual(refused.outcome, expected)
                self.assertIsNone(refused.data.get("threshold"))

    async def test_deterministic_node_executes_tool_and_outputs_data(self):
        manifest = AgentGraphDefinition(
            id="det-graph",
            name="Det Graph",
            entry_node_id="fetch",
            nodes=(
                DeterministicNode(
                    id="fetch",
                    label="Fetch Projects",
                    operation="gitlab_projects",
                    grant_id="grant1", error_outcome="failure",
                    inputs={"search": LiteralBinding(value="taskonaut")},
                    outputs=("projects",),
                    outcomes=("success", "failure"),
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="fetch", on_outcome="success", target_node_id=None),
                AgentEdge(id="e2", source_node_id="fetch", on_outcome="failure", target_node_id=None),
            ),
        )
        routes = self.graphs.route_pins(manifest)
        grant = Grant(id="grant1", kind="gitlab", revision=1, credential="c", read_only=False)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("run"), model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="det-graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch", started_at=datetime.now(UTC).isoformat()))

        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, "turn")
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            grants=[grant], graph=binding,
        )

        from unittest.mock import patch
        mock_tool = AsyncMock(return_value={"projects": [{"id": 1, "name": "taskonaut"}]})
        mock_recover = AsyncMock(return_value={"projects": [{"id": 1, "name": "taskonaut"}]})
        mock_runtime = SimpleNamespace(
            product_connections=SimpleNamespace(
                execution=SimpleNamespace(tool=mock_tool, recover_host_result=mock_recover),
            )
        )
        with patch("taskonaut.runtime.current", return_value=mock_runtime):
            stale = scope.graph
            scope.graph = stale.model_copy(update={"visit": 2})
            with self.assertRaises(PermissionError):
                await self.graphs.execute_deterministic(scope, "turn")
            mock_tool.assert_not_awaited()
            scope.graph = stale
            grant.policy["browser_only"] = True
            with self.assertRaises(PermissionError):
                await self.graphs.execute_deterministic(scope, "turn")
            mock_tool.assert_not_awaited()
            grant.policy.clear()
            result = await self.graphs.execute_deterministic(scope, "turn")
            recovered = await self.graphs.recover_deterministic(scope, "turn")
            self.assertEqual(result, recovered)
            mock_recover.assert_awaited_once()
            self.assertEqual(mock_recover.await_args.kwargs, mock_tool.await_args.kwargs)
            mock_recover.side_effect = PermissionError("No confirmed receipt")
            with self.assertRaisesRegex(PermissionError, "No confirmed receipt"):
                await self.graphs.recover_deterministic(scope, "turn")
            mock_tool.assert_awaited_once()
            async with self.sessions.begin() as db:
                run = await db.get(AgentGraphRun, "turn")
                run.transitions = manifest.limits.transitions
            with self.assertRaises(PermissionError):
                await self.graphs.execute_deterministic(scope, "turn")

        self.assertEqual(result.outcome, "success")
        self.assertEqual(result.data, {"projects": [{"id": 1, "name": "taskonaut"}]})
        mock_tool.assert_awaited_once()
        invocation = mock_tool.await_args.kwargs["host_invocation"]
        self.assertEqual((invocation.input_id, invocation.tool_name), ("turn", "gitlab_grant1_projects"))

    async def test_invalid_connector_query_is_safe_and_not_dispatched(self):
        import traceback
        from unittest.mock import patch

        from app.connectors import TOOLS
        from app.integrations.youtrack import Search

        from taskonaut.product_connector_execution import (
            CanonicalConnectorExecution,
            HostInvocation,
            HostRefusal,
        )

        operation = next(name for name, (_, _, schema, _) in TOOLS.items() if schema is Search)
        secret = "private-argument-marker"
        arguments = {"query": {"private": secret}}
        node = DeterministicNode(
            id="fetch", label="Search", operation=operation, grant_id="grant1",
            inputs={"query": LiteralBinding(value=arguments["query"])},
            outcomes=("success", "failure"), error_outcome="failure",
        )
        manifest = AgentGraphDefinition(
            id="invalid-query", name="Invalid query", entry_node_id=node.id, nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id=node.id, on_outcome=outcome,
                                  target_node_id=None) for outcome in node.outcomes),
        )
        routes = self.graphs.route_pins(manifest)
        grant = Grant(id="grant1", kind="youtrack", revision=1, credential="c", read_only=True,
                      policy={"product": {}})
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p",
                        role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("run"), model="test",
                        status="running", workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=manifest.id, revision=1,
                revision_digest="a" * 64, manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id=node.id, visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id=node.id,
                                   started_at=datetime.now(UTC).isoformat()))
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test",
                         grants=[grant], graph=binding)
        execution = CanonicalConnectorExecution(SimpleNamespace(database=self.database))
        runtime = SimpleNamespace(product_connections=SimpleNamespace(execution=execution))
        host = HostInvocation(
            run_id=scope.root_run_id, call_id=f"visit_{binding.visit}", input_id="turn",
            tool_name=f"youtrack_grant1_{operation.removeprefix('youtrack_')}", arguments=arguments,
        )
        with (patch.object(execution, "_authorize", new_callable=AsyncMock) as authorize,
              patch.object(execution, "call", new_callable=AsyncMock) as dispatch,
              patch("taskonaut.runtime.current", return_value=runtime)):
            with self.assertRaises(HostRefusal) as caught:
                await execution.tool(scope, grant, operation, arguments, host_invocation=host)
            self.assertEqual(caught.exception.reason, "invalid_arguments")
            self.assertEqual(str(caught.exception), "Operation failed.")
            formatted = "".join(traceback.format_exception(caught.exception))
            self.assertNotIn(secret, formatted)
            self.assertNotIn("ValidationError", formatted)
            result = await self.graphs.execute_deterministic(scope, "turn")
            self.assertEqual(result.outcome, "failure")
            self.assertEqual(result.data, {"failure_reason": "invalid_arguments"})
            self.assertEqual((result.summary, result.error), ("Operation failed.", "Operation failed."))
            self.assertNotIn(secret, result.model_dump_json())
            self.assertNotIn("ValidationError", result.model_dump_json())
            authorize.assert_not_awaited()
            dispatch.assert_not_awaited()

        valid = {"query": "ordinary query"}
        valid_host = replace(host, arguments=valid)
        self.assertEqual(execution._host_request(scope, grant, operation, valid, valid_host),
                         (host.tool_name, valid))

    async def test_deterministic_node_read_only_grant_mutation_refusal(self):
        manifest = AgentGraphDefinition(
            id="commit-graph",
            name="Commit Graph",
            entry_node_id="commit",
            nodes=(
                DeterministicNode(
                    id="commit",
                    label="Commit Change",
                    operation="gitlab_create_commit", grant_id="grant1", error_outcome="failure",
                    outcomes=("success", "failure"),
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="commit", on_outcome="success", target_node_id=None),
                AgentEdge(id="e2", source_node_id="commit", on_outcome="failure", target_node_id=None),
            ),
        )
        routes = self.graphs.route_pins(manifest)
        grant = Grant(id="grant1", kind="gitlab", revision=1, credential="c", read_only=True)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("run"), model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="commit-graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="commit", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="commit", started_at=datetime.now(UTC).isoformat()))

        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, "turn")
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            grants=[grant], graph=binding,
        )

        with self.assertRaisesRegex(PermissionError, "read-only; mutation is not authorized"):
            await self.graphs.execute_deterministic(scope, "turn")

    async def _retained_deterministic_scope(self, *, error_outcome=None):
        from taskonaut.agent_graph_contracts import GraphAuthorityPolicy
        from taskonaut.agent_graph_models import AgentGraphAuthority

        manifest = AgentGraphDefinition(
            id="recover-graph",
            name="Recover Graph",
            entry_node_id="fetch",
            nodes=(
                DeterministicNode(
                    id="fetch", label="Fetch", operation="gitlab_projects", grant_id="grant1",
                    outputs=("projects",),
                    outcomes=("success", "failure") if error_outcome else ("success",),
                    **({"error_outcome": error_outcome} if error_outcome else {}),
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="fetch", on_outcome="success", target_node_id=None),
                *((AgentEdge(id="e2", source_node_id="fetch", on_outcome="failure", target_node_id=None),)
                  if error_outcome else ()),
            ),
        )
        routes = self.graphs.route_pins(manifest)
        grant = Grant(id="grant1", kind="gitlab", revision=1, credential="c", read_only=False)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin",
                        enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt=self.security.seal("run"), model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=manifest.id, revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch",
                                   started_at=datetime.now(UTC).isoformat()))
        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, "turn")
        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test",
                         grants=[grant], graph=binding)
        policy = GraphAuthorityPolicy(
            models=(), tools=("gitlab_projects",), grants=("grant1",),
            capability_pins=self.graphs.capability_pins(("gitlab_projects",)),
            deadline=datetime.now(UTC) + timedelta(minutes=5), visits=32, transitions=32,
            model_steps=3, inference_requests=1, tool_calls=2, output_bytes=262144,
        )
        root_id = hashlib.sha256(b"graph-authority/root/turn").hexdigest()
        async with self.sessions.begin() as db:
            digest = await self.graphs._authority_scope_digest(db, scope)
            db.add(AgentGraphAuthority(
                id=root_id, root_turn_id="turn", parent_id=None, child_key="root",
                scope_digest=digest, manifest_digest=binding.manifest_digest,
                policy=policy.model_dump_json(),
            ))

        async def authorize(current, *, db, input_id):
            node, retained = await self.graphs._authorize_authority(db, current)
            return current.grants, node, retained

        self.database._authorize_scope.side_effect = authorize
        return replace(scope, authority_id=root_id)

    async def _failed_deterministic_dispatch(self, scope):
        from unittest.mock import patch

        tool = AsyncMock(side_effect=RuntimeError("provider unavailable"))
        recover = AsyncMock(return_value={"projects": [{"id": 1, "name": "taskonaut"}]})
        runtime = SimpleNamespace(product_connections=SimpleNamespace(
            execution=SimpleNamespace(tool=tool, recover_host_result=recover)))
        with (patch("taskonaut.runtime.current", return_value=runtime),
              self.assertRaisesRegex(RuntimeError, "Operation failed.")):
            await self.graphs.execute_deterministic(scope, "turn")
        tool.assert_awaited_once()
        async with self.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == "turn"))).all()
        output = next(row for row in rows if row.kind == "output")
        self.assertEqual((output.reserved_units, output.settled_units), (262144, None))
        self.assertEqual({row.kind for row in rows}, {"tool", "output"})
        return runtime, tool, recover, output

    async def test_defined_error_outcome_settles_the_failed_dispatch_output(self):
        from unittest.mock import patch

        scope = await self._retained_deterministic_scope(error_outcome="failure")
        tool = AsyncMock(side_effect=RuntimeError("provider unavailable"))
        runtime = SimpleNamespace(product_connections=SimpleNamespace(
            execution=SimpleNamespace(tool=tool)))
        with patch("taskonaut.runtime.current", return_value=runtime):
            result = await self.graphs.execute_deterministic(scope, "turn")
        self.assertEqual((result.outcome, result.error, result.data),
                         ("failure", "Operation failed.", {}))
        tool.assert_awaited_once()
        async with self.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == "turn",
                AgentGraphReservation.kind == "output",
            ))).all()
        self.assertEqual(len(rows), 1)
        encoded = result.model_dump_json().encode()
        self.assertEqual((rows[0].settled_units, rows[0].result_digest),
                         (len(encoded), hashlib.sha256(encoded).hexdigest()))

    async def test_recovery_uses_the_original_output_reservation(self):
        from unittest.mock import patch

        scope = await self._retained_deterministic_scope()
        runtime, tool, recover, output = await self._failed_deterministic_dispatch(scope)
        with patch("taskonaut.runtime.current", return_value=runtime):
            recovered = await self.graphs.recover_deterministic(scope, "turn")
        self.assertEqual(recovered.outcome, "success")
        self.assertEqual(recovered.data, {"projects": [{"id": 1, "name": "taskonaut"}]})
        tool.assert_awaited_once()
        recover.assert_awaited_once()
        async with self.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == "turn"))).all()
            settled = await db.get(AgentGraphReservation, output.id)
        self.assertEqual(len(rows), 2)
        encoded = recovered.model_dump_json().encode()
        self.assertEqual(settled.settled_units, len(encoded))
        self.assertEqual(settled.result_digest, hashlib.sha256(encoded).hexdigest())

    async def test_recovery_refuses_missing_foreign_or_unconfirmed_reservation(self):
        from unittest.mock import patch

        from pydantic_ai.exceptions import ToolFailed

        scope = await self._retained_deterministic_scope()
        runtime, tool, recover, output = await self._failed_deterministic_dispatch(scope)
        with patch("taskonaut.runtime.current", return_value=runtime):
            async with self.sessions.begin() as db:
                row = await db.get(AgentGraphReservation, output.id)
                row.fingerprint = "f" * 64
            with self.assertRaisesRegex(PermissionError, "original output reservation"):
                await self.graphs.recover_deterministic(scope, "turn")
            recover.assert_not_awaited()
            async with self.sessions.begin() as db:
                row = await db.get(AgentGraphReservation, output.id)
                row.fingerprint = output.fingerprint
                row.authority_id = "f" * 64
            with self.assertRaisesRegex(PermissionError, "original output reservation"):
                await self.graphs.recover_deterministic(scope, "turn")
            recover.assert_not_awaited()
            async with self.sessions.begin() as db:
                row = await db.get(AgentGraphReservation, output.id)
                await db.delete(row)
            with self.assertRaisesRegex(PermissionError, "original output reservation"):
                await self.graphs.recover_deterministic(scope, "turn")
            recover.assert_not_awaited()
            async with self.sessions.begin() as db:
                db.add(AgentGraphReservation(
                    id=output.id, turn_id=output.turn_id, visit=output.visit, kind="output",
                    identity=output.identity, authority_id=scope.authority_id,
                    fingerprint=output.fingerprint, reserved_units=output.reserved_units,
                ))
            recover.side_effect = ToolFailed(
                "The confirmed connector result is unavailable and will not be repeated.")
            with self.assertRaises(ToolFailed):
                await self.graphs.recover_deterministic(scope, "turn")
            tool.assert_awaited_once()
            async with self.sessions() as db:
                row = await db.get(AgentGraphReservation, output.id)
            self.assertIsNone(row.settled_units)
