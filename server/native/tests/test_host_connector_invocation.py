"""Host calls retain the same authority and durable connector identity as tools."""

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import traceback
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import test_gitlab_account_authority
from app.capabilities import CapabilityDescriptor
from app.connectors import TOOLS, Connectors, published_dispatch_authorization
from app.integrations.gitlab import (
    PREPARE_CI_REPAIR_OPERATION,
    PREPARE_COMMIT_OPERATION,
    PREPARE_REPAIR_OPERATION,
)
from native.tests.asyncio_debug import configure_loop_debug
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import event, select, update

from taskonaut.agent import Authority, HarnessActivityContext
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    ConnectorToolRef,
    DeterministicNode,
    GraphLimits,
    GraphParameter,
    GraphReference,
    InputBinding,
    LiteralBinding,
    NodeLimits,
    PredicateWait,
    ReferenceBinding,
    WaitNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.connections import admitted_catalog_operation, selected_connections
from taskonaut.connector_effects import load_evidence
from taskonaut.contracts import NativeToolInvocation, NewMessage, PreparedTurn
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
)
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Effect, Session, Turn, User
from taskonaut.product_connector_execution import HostInvocation


class HostConnectorFixture(unittest.IsolatedAsyncioTestCase):
    fixture_operation: str | None = None

    async def asyncSetUp(self):
        configure_loop_debug()
        task_tmpdir = os.environ.get("TMPDIR", tempfile.gettempdir())
        environment = patch.dict(os.environ, {"TMPDIR": task_tmpdir}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        tempdir = patch.object(tempfile, "tempdir", task_tmpdir)
        tempdir.start()
        self.addCleanup(tempdir.stop)
        await test_gitlab_account_authority.AccountAuthorityFixture.asyncSetUp(self)
        self.database.settings.artifact_bucket = ""
        operation = self.fixture_operation
        if operation is None:
            writes = ("write", "confirmed", "retains", "changed_original", "oversized", "uncertain")
            operation = ("gitlab_create_merge_request" if any(part in self._testMethodName for part in writes)
                         else "gitlab_projects")
            if "commit_workspace" in self._testMethodName:
                operation = "gitlab_create_commit"
            if "unknown_and_inference" in self._testMethodName or "refusal_preserves" in self._testMethodName:
                operation = "gitlab_api_read"
            if "repository_file_context" in self._testMethodName:
                operation = "gitlab_context_read"
        if "unknown_and_inference" not in self._testMethodName and "refusal_preserves" not in self._testMethodName:
            # This suite exercises host authority, not capability classification.
            # The generic API read has no confirmed mechanical policy in production,
            # so pin the fixture's operation explicitly and restore it afterwards.
            original_api_read = TOOLS["gitlab_api_read"]
            TOOLS["gitlab_api_read"] = CapabilityDescriptor(
                "gitlab", False, original_api_read[2], original_api_read[3],
                operation="gitlab_api_read", remote_inference=False,
            )
            self.addCleanup(TOOLS.__setitem__, "gitlab_api_read", original_api_read)
        self.client_patch.stop()
        saved_mr = {}

        def respond(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            self.assertEqual(request.url.host, "git.example.test")
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            path = request.url.path.removeprefix("/installation/api/v4")
            if hasattr(self, "ci_route"):
                response = self.ci_route(path, request)
                if response is not None:
                    return response
            if path == "/user" and request.method == "GET":
                return httpx.Response(200, json={"id": 918, "username": "synthetic", "name": "Synthetic"})
            if path == "/projects" and request.method == "GET":
                return httpx.Response(200, json=list(self.projects.values()), headers={"x-next-page": ""})
            if path == "/projects/9876/repository/files/readme.txt" and request.method == "GET":
                content = (f"Привет {self.credential}" + ("x" * 30000 if getattr(self, "large_file", False) else "")).encode()
                commit = ("b" if getattr(self, "large_file", False) else "a") * 40
                return httpx.Response(200, json={"file_name": "readme.txt", "file_path": "readme.txt",
                    "ref": request.url.params["ref"], "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                    "size": len(content), "content_sha256": hashlib.sha256(content).hexdigest(),
                    "blob_id": "c" * 40, "commit_id": commit, "last_commit_id": commit})
            if path == "/projects/9876/repository/branches/main" and request.method == "GET":
                return httpx.Response(200, json={"name": "main", "commit": {
                    "id": ("b" if getattr(self, "large_file", False) else "a") * 40}})
            if path == "/projects/9876/merge_requests" and request.method == "POST":
                body = json.loads(request.content)
                saved_mr.update(id=741, iid=7, project_id=9876, updated_at="2026-01-01T00:00:00Z", **body)
                if self.lose_ack:
                    raise httpx.ReadTimeout("Synthetic lost acknowledgement", request=request)
                return httpx.Response(201, json=saved_mr)
            if path == "/projects/9876/merge_requests/7" and request.method == "GET":
                return httpx.Response(200, json=saved_mr)
            raise AssertionError(f"Unexpected synthetic GitLab request: {request.method} {path}")

        transport = httpx.MockTransport(respond)
        client_patch = patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        client_patch.start()
        self.addCleanup(client_patch.stop)
        await self.admit(operation, grant_id="other" if "graph_grant_mismatch" in self._testMethodName else None)

    async def admit(self, operation, *, grant_id=None):
        output = ("state" if operation == "gitlab_merge_request_ci" else
                  "observations" if operation == "gitlab_context_read" else
                  "projects" if operation == "gitlab_projects" else "data")
        arguments = (self.ci_arguments() if operation == "gitlab_merge_request_ci" else
                     self.context_arguments() if operation == "gitlab_context_read" else
                     {"path": "/user"} if operation == "gitlab_api_read" else
                     {"project_id": "9876", "file_path": "readme.txt", "ref": "main"}
                     if operation == "gitlab_repository_file" else
                     self.write_args() if "write_target_busy" in self._testMethodName else {})
        outputs = (("state", "complete", "owner_checks_ready")
                   if operation == "gitlab_merge_request_ci" else (output,))
        busy_test = "write_target_busy" in self._testMethodName
        fetch = DeterministicNode(id="fetch", label="Fetch", operation=operation, grant_id=grant_id or self.grant.id,
                                  inputs={key: LiteralBinding(value=value) for key, value in arguments.items()},
                                  outputs=outputs, outcomes=("success", "failure") if busy_test else ("success",),
                                  error_outcome="failure" if busy_test else None)
        check = ConditionNode(id="check", label="Check", predicate="len(item) > 0",
                              inputs={"item": ReferenceBinding(node_id="fetch", field=output)},
                              outcomes=("true", "false", "missing", "error"))
        definition = AgentGraphDefinition(id="test-graph", name="Test graph", entry_node_id="fetch",
            nodes=(fetch, check), edges=(AgentEdge(id="next", source_node_id="fetch", on_outcome="success", target_node_id="check"),
            *((AgentEdge(id="failed", source_node_id="fetch", on_outcome="failure", target_node_id=None),) if busy_test else ()),
            *(AgentEdge(id=f"end-{outcome}", source_node_id="check", on_outcome=outcome, target_node_id=None)
              for outcome in check.outcomes)))
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("fixture")
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch", started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)

    def identity(self, operation, args, *, input_id="turn", call_id="visit_1"):
        return HostInvocation(self.scope.root_run_id, call_id, input_id,
                              f"gitlab_{self.grant.id[:8]}_{operation.removeprefix('gitlab_')}", args)

    def effect_id(self):
        return hashlib.sha256(f"turn:{self.scope.root_run_id}:visit_1".encode()).hexdigest()

    @staticmethod
    def write_args(*, title="Created"):
        return {"project_id": "9876", "source_branch": "feature", "target_branch": "main", "title": title}

    @staticmethod
    def ci_arguments():
        return {"project_id": "9876", "iid": 33, "mr_id": 71, "sha": "a" * 40,
                "source_branch": "feat/ci", "target_branch": "main"}

    @staticmethod
    def context_arguments():
        limits = {"requests": 10, "pages": 10, "items": 10, "bytes": 100000, "seconds": 60}
        facet = {"name": "file", "operation": "gitlab_repository_file",
                 "arguments": {"project_id": "9876", "file_path": "readme.txt", "ref": "main"},
                 "required": True, "max_age_seconds": 300, "refresh": "input", "limits": limits}
        return {"facets": [facet], "limits": limits, "native_input_bytes": 100000}


class HostInvocationChecks:
    async def test_commit_workspace_size_limit_keeps_redacted_draft(self):
        from sqlalchemy import select

        from taskonaut.models import Artifact
        from taskonaut.product_connector_execution import HostRefusal
        from taskonaut.storage import ObjectStore

        args = {
            "project_id": "9876", "start_sha": "a" * 40,
            "commit_message": f"Publish notes {self.credential}",
            "actions": [{"action": "create", "file_path": "notes.txt", "workspace_path": "notes.txt"}],
        }

        async def read(path):
            self.assertEqual(path, "notes.txt")
            return b"x" * (1024 * 1024 + 1)

        identity = self.identity("gitlab_create_commit", args)
        with (
            patch.object(self.service.execution, "_workspace_commit_reader", AsyncMock(return_value=read)),
            self.assertRaises(HostRefusal) as caught,
        ):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_create_commit", args, host_invocation=identity,
            )
        self.assertEqual(caught.exception.reason, "commit_file_size_limit")
        self.assertEqual(self.calls, [])
        async with self.database.sessions() as db:
            artifacts = list(await db.scalars(select(Artifact).where(
                Artifact.session_id == self.scope.session_id,
            )))
        drafts = [item for item in artifacts if item.name.startswith("commit-draft-")]
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        raw = await ObjectStore(self.database.settings, self.database.security).get(draft.digest)
        text = raw.decode()
        self.assertNotIn(self.credential, text)
        self.assertIn("[redacted]", text)
        payload = json.loads(text)
        self.assertEqual(payload["reason"], "commit_file_size_limit")
        self.assertEqual(payload["files"][0]["workspace_path"], "notes.txt")
        self.assertEqual(payload["files"][0]["workspace_bytes"], 1024 * 1024 + 1)
        self.assertLessEqual(len(raw), 256 * 1024)

        # A repeated pre-dispatch refusal reuses the same bounded artifact.
        with (
            patch.object(self.service.execution, "_workspace_commit_reader", AsyncMock(return_value=read)),
            self.assertRaises(HostRefusal) as repeated,
        ):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_create_commit", args, host_invocation=identity,
            )
        self.assertEqual(repeated.exception.reason, "commit_file_size_limit")
        async with self.database.sessions() as db:
            artifacts = list(await db.scalars(select(Artifact).where(
                Artifact.session_id == self.scope.session_id,
            )))
        self.assertEqual(len([item for item in artifacts if item.name.startswith("commit-draft-")]), 1)
        self.assertEqual(self.calls, [])

    async def test_host_unknown_and_inference_refused_before_provider(self):
        from app.capabilities import CapabilityDescriptor
        from app.connectors import TOOLS

        args = {"path": "/user"}
        name = "gitlab_api_read"
        provider, write, schema, description = TOOLS[name]
        for classification in (None, True):
            descriptor = CapabilityDescriptor(provider, write, schema, description, operation=name,
                                              remote_inference=classification)
            with (patch("app.capabilities.descriptor_for", return_value=descriptor),
                  self.assertRaisesRegex(ToolFailed, "not confirmed mechanical")):
                await self.service.execution.tool(self.scope, self.grant, name, args,
                                                  host_invocation=self.identity(name, args))
        self.assertEqual(self.calls, [])

    async def test_sdk_unknown_and_inference_refused_before_provider(self):
        from app.capabilities import CapabilityDescriptor
        from app.connectors import TOOLS

        name, args = "gitlab_api_read", {"path": "/user"}
        provider, write, schema, description = TOOLS[name]
        for classification in (None, True):
            descriptor = CapabilityDescriptor(provider, write, schema, description, operation=name,
                                              remote_inference=classification)
            with (patch("app.capabilities.descriptor_for", return_value=descriptor),
                  self.assertRaisesRegex(ToolFailed, "not confirmed mechanical")):
                ctx = test_gitlab_account_authority.AccountAuthorityTests.call_context(self)
                await self.service.execution.tool(self.scope, self.grant, name, args, ctx=ctx)
        self.assertEqual(self.calls, [])

    async def test_refusal_preserves_existing_reservation_and_failed_effect(self):
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphReservation(id="reserved", turn_id="turn", visit=1, kind="tool", identity="prior"))
            db.add(Effect(id="failed", session_id="session", turn_id="turn", actor_id="actor",
                          tool_name="prior", arguments="{}", fingerprint="f", state="failed"))
        args = {"path": "/user"}
        with self.assertRaisesRegex(ToolFailed, "not confirmed mechanical"):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", args,
                                              host_invocation=self.identity("gitlab_api_read", args))
        async with self.database.sessions() as db:
            reservation = await db.get(AgentGraphReservation, "reserved")
            effect = await db.get(Effect, "failed")
            self.assertEqual((reservation.kind, reservation.identity, effect.state), ("tool", "prior", "failed"))
        self.assertEqual(self.calls, [])

    async def test_mechanical_projects_reaches_synthetic_provider(self):
        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        result = await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {},
                                                   host_invocation=self.identity("gitlab_projects", {}))
        self.assertEqual(result["projects"][0]["id"], 42)
        self.assertEqual(len(self.calls), 1)

    async def test_sdk_mechanical_projects_reaches_synthetic_provider(self):
        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        ctx = test_gitlab_account_authority.AccountAuthorityTests.call_context(self)
        result = await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {}, ctx=ctx)
        self.assertEqual(result["projects"][0]["id"], 42)
        self.assertEqual(len(self.calls), 1)

    def counted_scope_checks(self):
        calls = []
        original = self.database.authorize_scope

        async def counted(scope, *, input_id=None, db=None, **options):
            if db is None:
                calls.append((scope, input_id))
            return await original(scope, input_id=input_id, db=db, **options)

        return calls, patch.object(self.database, "authorize_scope", new=counted)

    async def test_normal_read_authorize_reads_live_scope_once(self):
        await self.assert_single_live_check("gitlab_projects", {})

    async def test_host_write_authorize_reads_live_scope_once(self):
        await self.assert_single_live_check("gitlab_create_merge_request", self.write_args())

    async def test_host_read_reuses_one_binding_snapshot_for_credentials(self):
        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        host = self.identity("gitlab_projects", {})
        snapshots = []
        original_snapshot = self.service._read_grant_snapshot

        async def counted_snapshot(db, read):
            if db is None:
                snapshots.append(read)
            return await original_snapshot(db, read)

        with (
            patch.object(
                self.service, "instance_id_for_grant", wraps=self.service.instance_id_for_grant,
            ) as bindings,
            patch.object(self.service, "_read_grant_snapshot", new=counted_snapshot),
            patch.object(self.service, "check", wraps=self.service.check) as check,
        ):
            result = await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", {}, host_invocation=host,
            )
        self.assertEqual(result["projects"][0]["id"], 42)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(bindings.await_count, 1)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(check.await_count, 3)

    async def test_host_read_revocation_after_binding_denies_before_provider_io(self):
        from fastapi import HTTPException

        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        host = self.identity("gitlab_projects", {})
        original = self.service.credentials

        async def revoked(scope, grant, *, write=False):
            self.store.execute(
                "UPDATE connections SET encrypted=NULL,generation=generation+1 WHERE instance_id=?",
                (self.gitlab,),
            )
            return await original(scope, grant, write=write)

        with patch.object(self.service, "credentials", new=revoked), \
                self.assertRaises((HTTPException, PermissionError)):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", {}, host_invocation=host,
            )
        self.assertEqual(self.calls, [])

    async def assert_single_live_check(self, operation, arguments):
        host = self.identity(operation, arguments)
        calls, scope_check = self.counted_scope_checks()
        with scope_check:
            await self.service.execution._authorize(
                self.scope, self.grant, operation, arguments, "turn", host, None,
            )
        self.assertEqual(calls, [(self.scope, "turn")])
        self.assertEqual(self.calls, [])

    async def test_graph_authorize_reads_live_cursor_once(self):
        from sqlalchemy.ext.asyncio import AsyncSession

        original_get = AsyncSession.get
        reads = []

        async def get(db, entity, ident, **kwargs):
            if entity in (AgentGraphRun, AgentGraphVisit):
                reads.append(entity)
            return await original_get(db, entity, ident, **kwargs)

        async with self.database.sessions() as db:
            with patch.object(AsyncSession, "get", get):
                node = await self.database.graphs.authorize(db, self.scope)
        self.assertEqual(node.id, "fetch")
        self.assertEqual(reads.count(AgentGraphRun), 1)
        self.assertEqual(reads.count(AgentGraphVisit), 1)

    async def test_graph_authorize_observes_cursor_change_during_receipt_await(self):
        from sqlalchemy.ext.asyncio import AsyncSession

        original_scalar = AsyncSession.scalar
        changed = False

        async def revoke_after_receipt(db, statement, *args, **kwargs):
            nonlocal changed
            result = await original_scalar(db, statement, *args, **kwargs)
            if not changed and "taskonaut_events" in str(statement):
                changed = True
                async with self.database.sessions.begin() as other:
                    (await other.get(AgentGraphRun, "turn")).state = "stopped"
            return result

        async with self.database.sessions() as db:
            with patch.object(AsyncSession, "scalar", revoke_after_receipt), \
                    self.assertRaisesRegex(PermissionError, "no longer active"):
                await self.database.graphs.authorize(db, self.scope)
        self.assertTrue(changed)

    async def test_normal_read_authorize_checks_full_policy_from_live_grants(self):
        changed = replace(self.grant, policy={**self.grant.policy, "excluded_tools": ["gitlab_projects"]})
        scope = replace(self.scope, grants=[changed])
        host = self.identity("gitlab_projects", {})
        calls, scope_check = self.counted_scope_checks()
        with scope_check, self.assertRaisesRegex(PermissionError, "authority changed"):
            await self.service.execution._authorize(
                scope, changed, "gitlab_projects", {}, "turn", host, None,
            )
        self.assertEqual(calls, [(scope, "turn")])
        self.assertEqual(self.calls, [])

    async def test_normal_read_next_invocation_observes_grant_change_before_io(self):
        from app.connection_authority import set_policy
        from fastapi import HTTPException

        host = self.identity("gitlab_projects", {})
        calls, scope_check = self.counted_scope_checks()
        with scope_check:
            await self.service.execution._authorize(
                self.scope, self.grant, "gitlab_projects", {}, "turn", host, None,
            )
            self.assertEqual(calls, [(self.scope, "turn")])
            await asyncio.to_thread(
                set_policy, self.store, self.service.security, self.gitlab,
                True, False, ["gitlab_projects"],
            )
            with self.assertRaises((HTTPException, PermissionError)):
                await self.service.execution._authorize(
                    self.scope, self.grant, "gitlab_projects", {}, "turn", host, None,
                )
        self.assertEqual(calls, [(self.scope, "turn")] * 2)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", {}, host_invocation=host,
            )
        self.assertEqual(self.calls, [])

    async def test_normal_read_revocation_during_intermediate_await_refuses_before_dispatch(self):
        from app.connection_authority import set_policy
        from fastapi import HTTPException

        host = self.identity("gitlab_projects", {})
        graphs = self.database.graphs
        original_authorize = graphs.authorize
        revoked = False

        async def revoke_during_authorize(db, scope):
            nonlocal revoked
            if not revoked:
                revoked = True
                await asyncio.to_thread(
                    set_policy, self.store, self.service.security, self.gitlab,
                    True, False, ["gitlab_projects"],
                )
            return await original_authorize(db, scope)

        with patch.object(graphs, "authorize", new=revoke_during_authorize), \
                self.assertRaises((HTTPException, PermissionError)):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_projects", {}, host_invocation=host,
            )
        self.assertTrue(revoked)
        self.assertEqual(self.calls, [])

    async def test_normal_read_authorize_keeps_goal_contract_check(self):
        from datetime import UTC, datetime, timedelta

        from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
        from taskonaut.goal_models import Goal, GoalTurn

        terms = EngineeringGoalTerms(
            version=1, allowed_targets=("workspace:session",), allowed_effects=("read",),
            deadline=datetime.now(UTC) + timedelta(minutes=10), acceptance_phase="source",
        )
        snapshot = GoalContractSnapshot(
            generation=1, session_id="session", objective="Read projects", terms=terms,
        )
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=1,
                objective=self.database.security.seal("Read projects"), status="active", generation=1,
                model="test", connections=json.dumps([self.grant.id]), grants_key=self.scope.grants_key,
                contract_terms=self.database.security.seal(terms.model_dump_json()),
            ))
            db.add(GoalTurn(
                turn_id="turn", session_id="session", generation=1,
                contract_snapshot=self.database.security.seal(snapshot.model_dump_json()),
            ))
        scope = replace(self.scope, goal_generation=1, goal_contract=snapshot)
        host = self.identity("gitlab_projects", {})
        calls, scope_check = self.counted_scope_checks()
        with scope_check, self.assertRaisesRegex(PermissionError, "does not allow this target/effect"):
            await self.service.execution._authorize(
                scope, self.grant, "gitlab_projects", {}, "turn", host, None,
            )
        self.assertEqual(calls, [(scope, "turn")])
        self.assertEqual(self.calls, [])

    async def test_host_unbound_and_forged_identities_denied_before_io(self):
        args = {}
        identity = self.identity("gitlab_projects", args)
        for scope, forged in (
            (replace(self.scope, graph=None), identity),
            (self.scope, replace(identity, run_id="forged")),
            (self.scope, replace(identity, call_id="visit_2")),
        ):
            with self.assertRaises(ToolFailed):
                await self.service.execution.tool(scope, self.grant, "gitlab_projects", args, host_invocation=forged)
        self.assertEqual(self.calls, [])

    async def test_host_write_preserves_approval_policy_before_io(self):
        args = self.write_args()
        self.grant.policy["require_approval"] = True
        with self.assertRaisesRegex(PermissionError, "requires an approved"):
            await self.service.execution.tool(
                self.scope, self.grant, "gitlab_create_merge_request", args,
                host_invocation=self.identity("gitlab_create_merge_request", args),
            )
        self.assertEqual(self.calls, [])

    async def test_host_preserves_allowed_tools_and_effects_before_io(self):
        args = {}
        for key, value in (("allowed_tools", []), ("allowed_effects", ["write"])):
            self.grant.policy[key] = value
            with self.assertRaisesRegex(PermissionError, "policy does not permit"):
                await self.service.execution.tool(
                    self.scope, self.grant, "gitlab_projects", args,
                    host_invocation=self.identity("gitlab_projects", args),
                )
            self.grant.policy.pop(key)
        self.assertEqual(self.calls, [])

    async def test_graph_executes_connector_and_condition_from_persisted_output(self):
        from pydantic_ai import Conversation, ConversationTypeAdapter
        self.projects[42] = {"id": 42, "name": "Sample", "path_with_namespace": "group/sample"}
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(result.data["projects"][0]["id"], 42)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        self.assertFalse(await self.database.graphs.complete(self.scope, result, conversation, objects))
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, "turn")
        condition = await self.database.graphs.execute_condition(replace(self.scope, graph=binding), "turn")
        self.assertEqual(condition.outcome, "true")
        self.assertEqual(len(self.calls), 1)

    async def test_native_publication_and_ci_repair_keep_the_same_merge_request(self):
        await self._publish_and_repair()

    async def test_materialized_limit_reaches_host_only_before_dispatch(self):
        with patch("app.integrations.gitlab.MATERIALIZED_COMMIT_BYTES", 1):
            await self._publish_and_repair(refusal="commit_size_limit")

    async def test_commit_size_refusal_preserves_redacted_draft_artifact(self):
        from sqlalchemy import select

        from taskonaut.models import Artifact
        from taskonaut.storage import ObjectStore

        with patch("app.integrations.gitlab.MATERIALIZED_COMMIT_BYTES", 1):
            await self._publish_and_repair(refusal="commit_size_limit")
        async with self.database.sessions() as db:
            drafts = list(await db.scalars(select(Artifact).where(
                Artifact.name.like("commit-draft-%"),
            )))
        self.assertEqual(len(drafts), 1)
        raw = await ObjectStore(self.database.settings, self.database.security).get(drafts[0].digest)
        text = raw.decode()
        payload = json.loads(text)
        self.assertEqual(payload["reason"], "commit_size_limit")
        self.assertEqual(payload["files"][0]["file_path"], "probe.txt")
        self.assertNotIn(self.credential, text)

    async def test_moved_base_reports_unsent_commit_without_publishing(self):
        # SQLite tolerates a loop switch that invalidates a pooled asyncpg connection.
        loops = set()
        engine = self.database.engine.sync_engine

        def record_loop(*_):
            loops.add(asyncio.get_running_loop())

        event.listen(engine, "before_cursor_execute", record_loop)
        try:
            await self._publish_and_repair(refusal="stale_before_image")
        finally:
            event.remove(engine, "before_cursor_execute", record_loop)
        self.assertEqual(loops, {asyncio.get_running_loop()})

    async def _publish_and_repair(self, *, refusal=None):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        base, initial, repaired = ("a" * 40, "b" * 40, "c" * 40)
        project, target = "9876", "main"
        branch = head = None
        contents = {base: "original\n", initial: "broken\n", repaired: "valid\n"}
        title = "fix(TSK-1): CI proof"
        requested = []
        posted = []
        stamp = "2026-01-01T00:00:00Z"

        def respond(request):
            nonlocal branch, head
            path = request.url.path.removeprefix(f"/installation/api/v4/projects/{project}")
            requested.append((request.method, path))
            response = lambda value: httpx.Response(200, json=value, headers={"x-next-page": ""})
            if request.method == "POST":
                body = json.loads(request.content)
                posted.append((path, body))
                if path == "/repository/commits":
                    if head is None:
                        self.assertEqual(body["start_sha"], base)
                        branch, head = body["branch"], initial
                    else:
                        self.assertNotIn("start_sha", body)
                        self.assertEqual((body["branch"], head), (branch, initial))
                        head = repaired
                    self.assertEqual(body["actions"][0]["content"], contents[head])
                    self.assertIs(body["force"], False)
                    return response(commit(head))
                self.assertEqual((path, body["source_branch"], body["target_branch"]),
                                 ("/merge_requests", branch, target))
                self.assertEqual((body["title"], body["description"]), (title, "Задача: TSK-1"))
                return response(merge_request())
            if path == "":
                return response({"id": int(project), "default_branch": target})
            if path == "/repository/branches/main":
                current = repaired if refusal == "stale_before_image" else base
                return response({"name": target, "protected": True, "commit": {"id": current}})
            if path.startswith("/repository/branches/"):
                return response({"name": branch, "protected": False, "commit": {"id": head}}) if branch else httpx.Response(404)
            if path.startswith("/repository/commits/"):
                return response(commit(path.rsplit("/", 1)[-1] if not path.endswith("/" + str(branch)) else head))
            if path == "/repository/files/probe.txt":
                rev = request.url.params["ref"]
                raw = contents[rev].encode()
                return response({
                    "file_path": "probe.txt", "last_commit_id": rev, "ref": rev, "commit_id": rev,
                    "content_sha256": hashlib.sha256(raw).hexdigest(),
                    "blob_id": "d" * 40, "size": len(raw), "encoding": "base64",
                    "content": base64.b64encode(raw).decode(),
                })
            if path == "/merge_requests":
                return response([])
            if path == "/merge_requests/7":
                return response(merge_request())
            if path == "/pipelines":
                return response([pipeline()])
            if path == f"/pipelines/{pipeline()['id']}":
                return response(pipeline())
            if path == f"/pipelines/{pipeline()['id']}/jobs":
                return response([{"id": pipeline()["id"] + 100, "name": "required", "stage": "test",
                                  "pipeline": pipeline(), "status": pipeline()["status"], "allow_failure": False,
                                  "started_at": stamp, "finished_at": stamp}])
            if path == f"/pipelines/{pipeline()['id']}/trigger_jobs":
                return response([])
            raise AssertionError((request.method, path))

        def commit(sha):
            return {"id": sha, "parent_ids": [base if sha == initial else initial],
                    "message": title if sha == initial else "fix(TSK-1): repair CI proof"}

        def pipeline():
            return {"id": 31 if head == initial else 32, "project_id": int(project), "sha": head,
                    "source": "merge_request_event", "ref": "refs/merge-requests/7/head", "updated_at": stamp,
                    "status": "failed" if head == initial else "success", "web_url": "https://git.example.test/pipeline"}

        def merge_request():
            return {"id": 741, "iid": 7, "project_id": int(project), "source_project_id": int(project),
                    "target_project_id": int(project), "source_branch": branch, "target_branch": target,
                    "state": "opened", "title": title, "description": "Задача: TSK-1", "sha": head,
                    "head_pipeline": pipeline(), "updated_at": stamp}

        def deterministic(node_id, operation, inputs, outputs):
            return DeterministicNode(id=node_id, label=node_id, operation=operation, grant_id=self.grant.id,
                                     inputs=inputs, outputs=outputs, outcomes=("success",))

        lit = lambda value: LiteralBinding(value=value)
        ref = lambda node, field: ReferenceBinding(node_id=node, field=field)
        commit_outputs = ("project_id", "id", "branch", "start_sha")
        prepare = DeterministicNode(
            id="prepare", label="Validate supplied patch", operation=PREPARE_COMMIT_OPERATION, grant_id=self.grant.id,
            inputs={"project_id": lit(project), "start_sha": lit(base), "issue_key": lit("TSK-1"),
                    "prepared_patch": InputBinding(key="prepared_patch"), "open_merge_requests": lit([])},
            outputs=("actions", "commit_message", "title", "description"), outcomes=("success", "blocked"),
            error_outcome="blocked",
        )
        first = deterministic("commit", "gitlab_create_commit", {
            "project_id": lit(project), "start_sha": lit(base),
            "commit_message": ref(prepare.id, "commit_message"), "actions": ref(prepare.id, "actions"),
        }, (*commit_outputs, "failure_reason")).model_copy(update={"outcomes": ("success", "blocked"), "error_outcome": "blocked"})
        publish = deterministic("publish", "gitlab_create_merge_request", {
            "project_id": ref("commit", "project_id"), "source_branch": ref("commit", "branch"),
            "target_branch": lit(target), "title": ref(prepare.id, "title"), "description": ref(prepare.id, "description"),
        }, ("id", "iid", "project_id", "source_branch", "target_branch", "source_sha"))
        ci_inputs = {key: ref("publish", key) for key in ("project_id", "iid", "source_branch", "target_branch")}
        ci_inputs["mr_id"] = ref("publish", "id")
        ci = deterministic("ci", "gitlab_merge_request_ci", {**ci_inputs, "sha": ref("publish", "source_sha")},
                           ("state", "complete", "sha", "source_branch", "pipeline"))
        gate = ConditionNode(id="required-failed", label="Required failed", outcomes=("true", "false", "missing", "error"),
                             inputs={"state": ref("ci", "state"), "complete": ref("ci", "complete")},
                             predicate="complete is True and state == 'failed'")
        checked = deterministic("check-repair", PREPARE_REPAIR_OPERATION, {
            "project_id": ref("publish", "project_id"), "start_sha": ref("ci", "sha"), "issue_key": lit("TSK-1"),
            "review": lit([{"state": "failed", "error_code": "child_failure", "mapped_data": {
                "reviewed_head_sha": initial, "finding": {"file": "probe.txt", "related_files": []},
            }}]),
            "commit_message": lit(commit(repaired)["message"]),
            "actions": lit([{"action": "update", "file_path": "probe.txt",
                             "replace_exact": {"anchor": contents[initial], "replacement": contents[repaired]}}]),
        }, ("actions", "commit_message"))
        ci_checked = deterministic("check-ci-repair", PREPARE_CI_REPAIR_OPERATION, {
            "project_id": lit(project), "start_sha": lit(initial), "issue_key": lit("TSK-1"),
            "ci": lit({"project_id": project, "sha": initial, "complete": True, "state": "failed",
                       "required": [{"id": 41, "kind": "job", "status": "failed",
                                     "allow_failure": False, "failure_reason": "script_failure"}],
                       "advisory": []}),
            "bucket": lit("required"), "job_index": lit(0), "job_id": lit(41), "finding": lit("CI error"),
            "commit_message": ref(checked.id, "commit_message"), "actions": ref(checked.id, "actions"),
        }, ("actions", "commit_message"))
        repair = deterministic("repair", "gitlab_create_commit", {
            "project_id": ref("publish", "project_id"), "branch": ref("ci", "source_branch"),
            "start_sha": ref("ci", "sha"), "commit_message": ref(ci_checked.id, "commit_message"),
            "actions": ref(ci_checked.id, "actions"),
        }, commit_outputs)
        recheck = deterministic("recheck", "gitlab_merge_request_ci", {**ci_inputs, "sha": ref("repair", "id")},
                                ("state", "complete", "sha", "pipeline"))
        nodes = (prepare, first, publish, ci, gate, checked, ci_checked, repair, recheck)
        edges = tuple(AgentEdge(id=f"next-{node.id}", source_node_id=node.id,
                                on_outcome="true" if node is gate else "success",
                                target_node_id=nodes[index + 1].id if index + 1 < len(nodes) else None)
                      for index, node in enumerate(nodes))
        graph = AgentGraphDefinition(
            id="exact-publication", name="Exact publication", entry_node_id=prepare.id, nodes=nodes,
            parameters=(GraphParameter(key="prepared_patch", label="Verified patch", type="string", required=True),),
            edges=(*edges, AgentEdge(id="refuse-patch", source_node_id=prepare.id, on_outcome="blocked", target_node_id=None),
                   AgentEdge(id="stale-patch", source_node_id=first.id, on_outcome="blocked", target_node_id=None),
                   *(AgentEdge(id=f"end-{outcome}", source_node_id=gate.id, on_outcome=outcome, target_node_id=None)
                     for outcome in gate.outcomes[1:])),
        )
        graphs = self.database.graphs
        self.assertEqual(graphs.publication_commit_node(graph, publish), first)
        bad = publish.model_copy(update={"inputs": {**publish.inputs, "source_branch": lit("taskonaut/unrelated")}})
        with self.assertRaisesRegex(ValueError, "same commit receipt"):
            graphs.publication_commit_node(graph, bad)
        foreign = publish.model_copy(update={"grant_id": "another-grant"})
        with self.assertRaisesRegex(ValueError, "selected GitLab grant"):
            graphs.publication_commit_node(graph, foreign)
        draft = await graphs.save(graph, 0, self.user)
        publication = await graphs.publish(graph.id, draft.version, self.user)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)

        async def admit(session_id, bundle):
            async with self.database.sessions.begin() as db:
                db.add(Session(id=session_id, owner_id="actor", model=self.database.settings.default_model,
                               visibility="private", surface="web"))
            turn = await self.database.submit(self.user, session_id, NewMessage(
                prompt="Verify one candidate", request_key=session_id, connections=[self.grant.id],
                graph=publication.graph, parameters={"prepared_patch": json.dumps(bundle)},
            ))
            async with self.database.sessions.begin() as db:
                (await db.get(Turn, turn.id)).status = "starting"
                session = await db.get(Session, session_id)
                session.active_turn, session.status = turn.id, "queued"
            prepared = await self.database.prepare(turn.id)
            conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=turn.id)).decode()
            return turn, prepared, conversation

        async def execute_prepare(prepared, turn):
            with (
                patch.object(self.service, "credentials", AsyncMock(side_effect=AssertionError("Credential access"))) as credentials,
                patch("taskonaut.product_connector_execution.source_database",
                      AsyncMock(side_effect=AssertionError("Source adapter dispatch"))) as source_dispatch,
            ):
                result = await graphs.execute_deterministic(prepared.scope, turn.id)
            credentials.assert_not_awaited()
            source_dispatch.assert_not_awaited()
            self.assertEqual(requested, [])
            return result

        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        results = {}
        transport = httpx.MockTransport(respond)
        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
              patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: self.original_client(transport=transport, **kw))):
            turn, refused, conversation = await admit("incomplete", {"title": title})
            connection = next(item for item in selected_connections(refused.scope) if item.grant.id == self.grant.id)
            self.assertIsNone(admitted_catalog_operation(connection, PREPARE_COMMIT_OPERATION))
            self.assertIsNone(admitted_catalog_operation(connection, PREPARE_REPAIR_OPERATION))
            self.assertIsNone(admitted_catalog_operation(connection, PREPARE_CI_REPAIR_OPERATION))
            stopped = await execute_prepare(refused, turn)
            self.assertEqual((stopped.outcome, stopped.data), ("blocked", {"failure_reason": "invalid_prepared_patch"}))
            self.assertTrue(await graphs.complete(refused.scope, stopped, conversation, objects))

            turn, prepared, conversation = await admit("publication", {
                "project_id": project, "start_sha": base, "commit_message": title, "title": title,
                "description": "Задача: TSK-1",
                "actions": [{"action": "update", "file_path": "probe.txt", "last_commit_id": base,
                             "replace_exact": {"anchor": contents[base], "replacement": contents[initial]}}],
            })
            for node in nodes:
                scope = prepared.scope
                self.assertEqual(scope.graph.node_id, node.id)
                if node is prepare:
                    result = await execute_prepare(prepared, turn)
                elif node is gate:
                    result = await graphs.execute_condition(scope, turn.id)
                else:
                    result = await graphs.execute_deterministic(scope, turn.id)
                results[node.id] = result.data
                finished = await graphs.complete(scope, result, conversation, objects)
                if refusal and node is first:
                    self.assertTrue(finished)
                    self.assertEqual((result.outcome, result.data), ("blocked", {"failure_reason": refusal}))
                    self.assertIn("before the commit was sent" if refusal == "stale_before_image"
                                  else "No commit was sent", result.summary)
                    self.assertNotIn(repaired, result.model_dump_json())
                    self.assertFalse(posted)
                    return
                if not finished:
                    prepared = await graphs.begin(prepared, objects)
        self.assertTrue(finished)
        self.assertIsNone(results["commit"]["failure_reason"])
        self.assertEqual([path for path, _ in posted],
                         ["/repository/commits", "/merge_requests", "/repository/commits"])
        self.assertEqual((results["publish"]["source_sha"], results["repair"]["start_sha"]), (initial, initial))
        self.assertEqual((results["ci"]["state"], results["recheck"]["state"]), ("failed", "ready"))
        self.assertEqual((results["ci"]["iid"], results["recheck"]["iid"]), (7, 7))
        self.assertEqual((results["ci"]["sha"], results["recheck"]["sha"]), (initial, repaired))

    async def test_submitted_root_narrowed_connector_dispatch_accounts_output(self):
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        node = DeterministicNode(id="fetch", label="Fetch", operation="gitlab_api_read", grant_id=self.grant.id,
                                 inputs={"path": LiteralBinding(value="/user")}, outputs=("data",),
                                 outcomes=("success",))
        definition = AgentGraphDefinition(id="child-seam", name="Child seam", entry_node_id="fetch",
            nodes=(node,), edges=(AgentEdge(id="end", source_node_id="fetch", on_outcome="success",
                                           target_node_id=None),), limits=GraphLimits(tool_calls=1))
        await self.database.graphs.save(definition, 0, self.user)
        await self.database.graphs.publish(definition.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="seam-session", owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "seam-session", NewMessage(
            prompt="Read the selected account", request_key="seam", connections=[self.grant.id],
            graph=GraphReference(id=definition.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            current = await db.get(Turn, turn.id)
            current.status = "starting"
            session = await db.get(Session, "seam-session")
            session.active_turn = turn.id
            session.status = "queued"
        prepared = await self.database.prepare(turn.id)
        self.assertIsNotNone(prepared.scope.authority_id)
        with self.assertRaisesRegex(PermissionError, "authority reference is missing"):
            await self.database.graphs.execute_deterministic(replace(prepared.scope, authority_id=None), turn.id)
        with self.assertRaisesRegex(PermissionError, "authority reference is missing"):
            await self.database.authorize_scope(replace(prepared.scope, graph=None, authority_id=None))
        self.assertEqual(self.calls, [])
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            denied = await self.database.graphs.narrow_authority(
                db, prepared.scope, "denied", policy.model_copy(update={"tools": (), "capability_pins": ()}),
            )
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        with self.assertRaises(PermissionError), patch(
            "taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service),
        ):
            await self.database.graphs.execute_deterministic(replace(prepared.scope, authority_id=denied.id), turn.id)
        self.assertEqual(self.calls, [])
        class ChangedArguments(BaseModel):
            path: int

        original = TOOLS["gitlab_api_read"]
        changed = CapabilityDescriptor(original[0], original[1], ChangedArguments, original[3],
                                       operation="gitlab_api_read", remote_inference=False)
        with patch.dict(TOOLS, {"gitlab_api_read": changed}), self.assertRaisesRegex(PermissionError, "schema or policy"):
            await self.database.graphs.execute_deterministic(replace(prepared.scope, authority_id=child.id), turn.id)
        changed_policy = CapabilityDescriptor(original[0], original[1], original[2], original[3],
                                              operation="gitlab_api_read", approval="always", remote_inference=False)
        with patch.dict(TOOLS, {"gitlab_api_read": changed_policy}), self.assertRaisesRegex(PermissionError, "schema or policy"):
            await self.database.graphs.execute_deterministic(replace(prepared.scope, authority_id=child.id), turn.id)
        self.assertEqual(self.calls, [])
        child_scope = replace(prepared.scope, authority_id=child.id)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(child_scope, turn.id)
        self.assertEqual(result.data["data"]["id"], 918)
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(next(row for row in rows if row.kind == "output").settled_units,
                             len(result.model_dump_json().encode()))
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await self.database.graphs.reserve(db, prepared.scope, "tool", "another-operation", fingerprint="other")
            await self.database.graphs.reserve(db, prepared.scope, "output", "remaining-output", fingerprint="other",
                                              units=policy.output_bytes - len(result.model_dump_json().encode()))
        async with self.database.sessions.begin() as db:
            with self.assertRaises(GraphBudgetExceeded):
                await self.database.graphs.reserve(db, child_scope, "output", "excess-output", fingerprint="other", units=1)
        with self.assertRaises(PermissionError), patch(
            "taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service),
        ):
            await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(len(self.calls), 1)

    async def test_submitted_multinode_keeps_authority_across_transition(self):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        fetch = DeterministicNode(id="fetch", label="Fetch", operation="gitlab_api_read", grant_id=self.grant.id,
            inputs={"path": LiteralBinding(value="/user")}, outputs=("data",), outcomes=("success",))
        condition = ConditionNode(id="check", label="Check", predicate="len(item) > 0",
            inputs={"item": ReferenceBinding(node_id="fetch", field="data")},
            outcomes=("true", "false", "missing", "error"))
        graph = AgentGraphDefinition(id="multi-seam", name="Multi seam", entry_node_id="fetch",
            nodes=(fetch, condition), edges=(AgentEdge(id="next", source_node_id="fetch", on_outcome="success",
                target_node_id="check"), *(AgentEdge(id=f"end-{outcome}", source_node_id="check",
                    on_outcome=outcome, target_node_id=None) for outcome in condition.outcomes)))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="multi-session", owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "multi-session", NewMessage(
            prompt="Read and check", request_key="multi", connections=[self.grant.id],
            graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "multi-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        authority_id = prepared.scope.authority_id
        self.assertIsNotNone(authority_id)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=turn.id)).decode()
        self.assertFalse(await self.database.graphs.complete(prepared.scope, result, conversation, objects))
        next_prepared = await self.database.graphs.begin(prepared, objects)
        self.assertEqual(next_prepared.scope.authority_id, authority_id)
        condition_result = await self.database.graphs.execute_condition(next_prepared.scope, turn.id)
        self.assertEqual(condition_result.outcome, "true")
        self.assertTrue(await self.database.graphs.complete(next_prepared.scope, condition_result, conversation, objects))

    async def test_failed_deterministic_output_still_reaches_the_condition_missing_outcome(self):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        fetch = DeterministicNode(
            id="fetch", label="Fetch", operation="gitlab_projects", grant_id=self.grant.id,
            inputs={"search": LiteralBinding(value="taskonaut")}, outputs=("projects",),
            outcomes=("success", "failure"), success_outcome="success", error_outcome="failure",
        )
        condition = ConditionNode(
            id="check", label="Check", predicate="len(projects) > 0",
            inputs={"projects": ReferenceBinding(node_id="fetch", field="projects")},
            outcomes=("true", "false", "missing", "error"),
        )
        graph = AgentGraphDefinition(
            id="failed-upstream", name="Failed upstream", entry_node_id="fetch",
            nodes=(fetch, condition),
            edges=(
                AgentEdge(id="success", source_node_id="fetch", on_outcome="success", target_node_id="check"),
                AgentEdge(id="failure", source_node_id="fetch", on_outcome="failure", target_node_id="check"),
                *(AgentEdge(id=f"end-{outcome}", source_node_id="check", on_outcome=outcome, target_node_id=None)
                  for outcome in condition.outcomes),
            ),
        )
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="failed-session", owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "failed-session", NewMessage(
            prompt="Read and check", request_key="failed-upstream",
            connections=[self.grant.id], graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "failed-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)), \
                patch.object(self.service.execution, "tool", new=AsyncMock(side_effect=RuntimeError("provider failed"))):
            result = await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(result.outcome, "failure")
        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=turn.id)).decode()
        self.assertFalse(await self.database.graphs.complete(prepared.scope, result, conversation, objects))
        next_prepared = await self.database.graphs.begin(prepared, objects)
        self.assertEqual(next_prepared.scope.graph.node_id, "check")
        condition_result = await self.database.graphs.execute_condition(next_prepared.scope, turn.id)
        self.assertEqual(condition_result.outcome, condition.missing_outcome)

    async def test_narrowed_model_request_uses_native_transport_and_shared_limits(self):
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias), outcomes=("done",),
                         limits=NodeLimits(inference_requests=4))
        graph = AgentGraphDefinition(id="inference-seam", name="Inference seam", entry_node_id="agent",
            nodes=(node,), edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
            limits=GraphLimits(model_steps=2, inference_requests=4))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="inference-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "inference-session", NewMessage(
            prompt="Synthetic request", request_key="inference", graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "inference-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        child_scope = replace(prepared.scope, authority_id=child.id)
        calls = []

        class ResponseStream(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"id":"synthetic","output":[],"usage":{"input_tokens":1}}'

        async def external(request):
            calls.append(request.url.path)
            if json.loads(request.content).get("input") == "fail":
                raise httpx2.ReadTimeout("Synthetic unavailable upstream", request=request)
            return httpx2.Response(200, stream=ResponseStream(), headers={"content-type": "application/json"})

        transport = InferenceUsageTransport(httpx2.MockTransport(external), route=route, settings=self.database.settings)

        async def send(scope, identity, payload):
            activity = InferenceActivity(self.database, scope, identity, logical_identity=identity)
            with INFERENCE_ACTIVITY.set(activity):
                request = httpx2.Request("POST", "https://synthetic.invalid/v1/responses", json=payload)
                response = await transport.handle_async_request(request)
                return await response.aread()

        self.assertIn(b"synthetic", await send(child_scope, "operation", {"model": route.model}))
        self.assertEqual(len(calls), 1)
        with self.assertRaises(PermissionError):
            await send(child_scope, "operation", {"model": route.model, "input": "changed"})
        # an identical retry of the same logical request reuses its
        # reservation and dispatches again; only a changed fingerprint conflicts.
        self.assertIn(b"synthetic", await send(child_scope, "operation", {"model": route.model}))
        with self.assertRaises(httpx2.ReadTimeout):
            await send(child_scope, "failed-operation", {"model": route.model, "input": "fail"})
        with self.assertRaises(httpx2.ReadTimeout):
            await send(child_scope, "failed-operation", {"model": route.model, "input": "fail"})
        with self.assertRaises(GraphBudgetExceeded):
            await send(prepared.scope, "another", {"model": route.model})
        self.assertEqual(len(calls), 4)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(InferenceUsage).where(InferenceUsage.turn_id == turn.id))).all()
            self.assertEqual({row.status for row in rows}, {"completed", "failed"})
            usage = next(row for row in rows if row.status == "completed")
            self.assertEqual((usage.graph_run_id, usage.authority_root_id, usage.authority_id),
                             (turn.id, turn.id, child.id))

    async def prepare_predicate_wait(self):
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        node = WaitNode(id="wait", label="Wait", outcomes=("satisfied", "timeout", "unavailable"),
            wait=PredicateWait(operation="gitlab_api_read", grant_id=self.grant.id,
                               predicate='result["data"]["id"] == 918', interval_seconds=5, max_attempts=2),
            timeout_seconds=30, reason="Wait for account", inputs={"path": LiteralBinding(value="/user")})
        graph = AgentGraphDefinition(id="wait-seam", name="Wait seam", entry_node_id="wait", nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="wait", on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="wait-session", owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "wait-session", NewMessage(
            prompt="Wait for account", request_key="wait", connections=[self.grant.id],
            graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "wait-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        prepared.scope = replace(prepared.scope, authority_id=child.id)
        return turn, prepared

    async def test_predicate_wait_rechecks_actor_before_recording_pending_attempt(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared = await self.prepare_predicate_wait()
        graphs = self.database.graphs
        inputs = graphs.resolve_node_inputs

        async def revoke_during_inputs(db, scope, *args, **kwargs):
            result = await inputs(db, scope, *args, **kwargs)
            await db.execute(update(User).where(User.id == scope.actor_id).values(auth_version=2))
            return result

        waits = GraphWaits(self.database)
        with (patch.object(graphs, "resolve_node_inputs", side_effect=revoke_during_inputs),
              patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
              self.assertRaises(PermissionError)):
            await waits.advance(prepared.scope, turn.id)
        self.assertEqual(self.calls, [])
        async with self.database.sessions() as db:
            self.assertIsNone(await waits.progress(db, prepared.scope.graph))
            self.assertIsNone(await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id,
            )))

    async def test_predicate_wait_revocation_after_reservation_refuses_before_read(self):
        from app.connection_authority import set_policy
        from fastapi import HTTPException

        from taskonaut.agent_graph_wait import GraphWaits
        from taskonaut.connections import require_reservations

        turn, prepared = await self.prepare_predicate_wait()
        revoked = False

        async def revoke(*args, **kwargs):
            nonlocal revoked
            await require_reservations(*args, **kwargs)
            await asyncio.to_thread(
                set_policy, self.store, self.service.security, self.gitlab, True, False, ["gitlab_api_read"],
            )
            revoked = True

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            patch("taskonaut.connections.require_reservations", side_effect=revoke),
            self.assertRaises((HTTPException, PermissionError)),
        ):
            await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertTrue(revoked)
        self.assertEqual(self.calls, [])

    async def test_narrowed_predicate_wait_uses_connector_and_shared_reservations(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared = await self.prepare_predicate_wait()
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions.begin() as db:
            row = await db.get(Turn, turn.id)
            row.preparation = self.database.security.seal(TypeAdapter(PreparedTurn).dump_json(prepared))
        resumed = await self.database.prepare(turn.id)
        self.assertEqual(resumed.scope.authority_id, prepared.scope.authority_id)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            replay = await GraphWaits(self.database).advance(resumed.scope, turn.id)
        self.assertEqual(replay.result, decision.result)
        self.assertEqual(replay.progress.deadline, decision.progress.deadline)
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(len(rows), 2)
            self.assertGreater(next(row.settled_units for row in rows if row.kind == "output"), 0)

    async def test_predicate_wait_reuses_one_transaction_local_scope_per_transaction(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared = await self.prepare_predicate_wait()
        graphs = self.database.graphs
        original_scope = self.database._authorize_scope
        original_authorize = graphs.authorize
        original_visit = graphs._authorize_visit
        visits = 0
        direct_scope_visits: list[int] = []
        direct_authorize_calls: list[bool] = []

        async def visit(*args, **kwargs):
            nonlocal visits
            visits += 1
            return await original_visit(*args, **kwargs)

        async def scope_result(*args, **kwargs):
            caller = traceback.extract_stack(limit=2)[-2].name
            before = visits
            result = await original_scope(*args, **kwargs)
            if caller == "advance":
                direct_scope_visits.append(visits - before)
            return result

        async def authorize(*args, **kwargs):
            if traceback.extract_stack(limit=2)[-2].name == "advance":
                direct_authorize_calls.append(True)
            return await original_authorize(*args, **kwargs)

        with (
            patch.object(graphs, "_authorize_visit", new=visit),
            patch.object(self.database, "_authorize_scope", new=scope_result),
            patch.object(graphs, "authorize", new=authorize),
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
        ):
            decision = await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
        self.assertEqual(len(self.calls), 1)
        # Each of advance's two transactions takes one transaction-local scope
        # result whose single visit authorization includes policy verification.
        # The former extra graphs.authorize calls at open and settlement are gone.
        self.assertEqual(direct_scope_visits, [1, 1])
        self.assertEqual(direct_authorize_calls, [])

    async def test_predicate_wait_rechecks_live_authority_after_provider_io(self):
        from taskonaut.agent_graph_wait import GraphWaits

        turn, prepared = await self.prepare_predicate_wait()
        original = self.service.execution.tool

        async def revoke_after_read(*args, **kwargs):
            result = await original(*args, **kwargs)
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(auth_version=2))
            return result

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            patch.object(self.service.execution, "tool", side_effect=revoke_after_read),
            self.assertRaises(PermissionError),
        ):
            await GraphWaits(self.database).advance(prepared.scope, turn.id)
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            progress = await GraphWaits(self.database).progress(db, prepared.scope.graph)
        self.assertNotEqual(progress.state, "satisfied")

    async def test_agent_connector_uses_one_retained_invocation(self):
        from pydantic_ai import RunContext
        from pydantic_ai.durable_exec.temporal._toolset import CallToolParams
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.usage import RunUsage
        from temporalio.worker import ExecuteActivityInput

        from taskonaut.execution import AuthorizedActivity

        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
                         tools=(ConnectorToolRef(operation="gitlab_api_read"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="agent-connector", name="Agent connector", entry_node_id="agent",
            nodes=(node,), edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="agent-connector-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "agent-connector-session", NewMessage(
            prompt="Read account", request_key="agent-connector", connections=[self.grant.id],
            graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "agent-connector-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        scope = replace(prepared.scope, authority_id=child.id)
        grant = scope.grants[0]
        toolset = self.service._canonical_tools(scope, grant)
        name = f"gitlab_{grant.id[:8]}_api_read"
        definition = replace(toolset.tools["api_read"].tool_def, name=name)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                         tool_call_id="call-1", metadata={})
        call = ToolCallPart(name, {"path": "/user"}, tool_call_id="call-1")
        authority = Authority(self.database)
        args = await authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"path": "/user"})
        first_receipt = ctx.metadata["taskonaut_tool_invocations"]["call-1"]

        async def handler(arguments):
            wire = CallToolParams(name=name, tool_args=arguments, tool_def=definition,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx))

            async def execute_activity(_input):
                return await self.service.execution.tool(scope, grant, "gitlab_api_read", arguments, ctx=ctx)

            downstream = SimpleNamespace(execute_activity=execute_activity)
            interceptor = AuthorizedActivity(downstream, self.database)
            activity_input = ExecuteActivityInput(fn=execute_activity, args=[wire, scope], executor=None, headers={})
            info = SimpleNamespace(activity_type="agent__taskonaut__toolset__taskonaut_connections__call_tool",
                workflow_namespace="test", workflow_id="workflow", workflow_run_id="run",
                activity_id="activity", attempt=1)
            with patch("taskonaut.execution.activity.info", return_value=info):
                return await interceptor.execute_activity(activity_input)

        result = await authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
        self.assertEqual(result["data"]["id"], 918)
        self.assertEqual(len(self.calls), 1)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(len(rows), 2)
            self.assertGreater(next(row.settled_units for row in rows if row.kind == "output"), 0)
        tampered = {**first_receipt, "arguments_json": '{"path":"/changed"}'}
        tampered_ctx = replace(ctx, metadata={
            **ctx.metadata,
            "taskonaut_tool_invocations": {**ctx.metadata.get("taskonaut_tool_invocations", {}), "call-1": tampered},
            "taskonaut_tool_invocation": tampered,
        })
        with self.assertRaises(ValidationError):
            await self.service.execution.tool(scope, grant, "gitlab_api_read", {"path": "/user"}, ctx=tampered_ctx)
        tampered["fingerprint"] = NativeToolInvocation.request_fingerprint(
            operation=tampered["operation"], grant_id=tampered["grant_id"],
            definition_digest=tampered["definition_digest"], arguments={"path": "/changed"},
            input_id=tampered["input_id"],
        )
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(scope, grant, "gitlab_api_read", {"path": "/changed"}, ctx=tampered_ctx)
        self.assertEqual(len(self.calls), 1)
        await authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"path": "/user"})
        self.assertEqual(ctx.metadata["taskonaut_tool_invocation"], first_receipt)
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(scope, grant, "gitlab_api_read", {"path": "/user"}, ctx=ctx)
        with self.assertRaises(PermissionError):
            await authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"path": "/changed"})
        root_ctx = replace(ctx, deps=prepared.scope, metadata={})
        with self.assertRaises(PermissionError):
            await authority.before_tool_execute(root_ctx, call=call, tool_def=definition, args={"path": "/user"})
        self.assertEqual(len(self.calls), 1)

    async def test_host_denied_before_provider_io(self):
        args = {}
        for identity in (None, self.identity("gitlab_projects", args, input_id="stale"),
                         self.identity("gitlab_project", args)):
            with self.assertRaises((PermissionError, ToolFailed)):
                await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", args,
                                                  host_invocation=identity)
        self.assertEqual(self.calls, [])

    async def test_host_capture_uses_original_identity(self):
        args = {}
        capture = AsyncMock()
        self.service.source_captures = capture
        before = datetime.now(UTC)
        await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", args,
                                          host_invocation=self.identity("gitlab_projects", args))
        after = datetime.now(UTC)
        binding = capture.retain.await_args.args[0]
        self.assertEqual((binding.run_id, binding.call_id, binding.input_id), (self.scope.root_run_id, "visit_1", "turn"))
        self.assertLessEqual(before, binding.invocation_started_at)
        self.assertLessEqual(binding.invocation_started_at, binding.invocation_finished_at)
        self.assertLessEqual(binding.invocation_finished_at, after)
        self.assertEqual(len(self.calls), 1)

    async def test_host_capture_persists_input_and_invocation_interval(self):
        from sqlalchemy import select

        from taskonaut.models import Artifact
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore

        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        self.service.source_captures = SourceCaptures(self.database, objects, self.service)
        before = datetime.now(UTC)
        await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {},
                                          host_invocation=self.identity("gitlab_projects", {}))
        after = datetime.now(UTC)
        async with self.database.sessions() as db:
            artifact = (await db.scalars(select(Artifact))).one()
        envelope = json.loads(await objects.get(artifact.digest))
        self.assertEqual((envelope["input_id"], envelope["run_id"], envelope["call_id"]),
                         ("turn", self.scope.root_run_id, "visit_1"))
        start = datetime.fromisoformat(envelope["invocation_started_at"])
        finish = datetime.fromisoformat(envelope["invocation_finished_at"])
        self.assertTrue(before <= start <= finish <= after)
        self.assertNotIn(self.credential, json.dumps(envelope))
        await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {},
                                          host_invocation=self.identity("gitlab_projects", {}))
        async with self.database.sessions() as db:
            artifacts = list(await db.scalars(select(Artifact)))
        self.assertEqual([item.id for item in artifacts], [artifact.id])
        self.assertEqual(json.loads(await objects.get(artifacts[0].digest)), envelope)


class RepositoryContextChecks:
    async def test_repository_file_context_roundtrip(self):
        from app.context_contracts import ContextRequirements
        from fastapi import HTTPException
        from pydantic import TypeAdapter
        from sqlalchemy import select

        from taskonaut.artifact_materialization import ArtifactMaterialization
        from taskonaut.context.contracts import CaptureRef
        from taskonaut.context.preparation import ContextPreparation
        from taskonaut.contracts import PreparedTurn
        from taskonaut.models import Artifact
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore

        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = captures
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.preparation = self.database.security.seal(TypeAdapter(PreparedTurn).dump_json(
                PreparedTurn(scope=self.scope, prompt="")))
        args = self.context_arguments()
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            dispatched = await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(dispatched.outcome, "success")
        self.assertEqual(dispatched.data["observations"][0]["coverage"]["state"], "complete")
        async with self.database.sessions() as db:
            reservations = list(await db.scalars(select(AgentGraphReservation)))
        self.assertEqual([(item.kind, item.visit) for item in reservations], [("tool", 1)])
        async with self.database.sessions() as db:
            capture = (await db.scalars(select(Artifact))).one()
        ref = CaptureRef(turn_id="turn", run_id=self.scope.root_run_id, call_id="visit_1",
                         capture_id=capture.id, digest=capture.digest)
        facet = args["facets"][0]
        requirements = ContextRequirements.model_validate(args)
        service = ContextPreparation(captures)
        manifest = await service.prepare(self.scope, "turn", requirements, {"file": ref}, boundary="input")
        self.assertEqual(manifest, await service.prepare(self.scope, "turn", requirements, {"file": ref}, boundary="input"))
        package = await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        self.assertIn("Привет", package.content)
        self.assertNotIn(self.credential, package.content)
        self.assertEqual(package.bytes, len(package.content.encode()))
        self.assertEqual(package.sha256, hashlib.sha256(package.content.encode()).hexdigest())
        self.assertEqual(json.loads(package.content)["manifest"]["evidence"][0]["current_state"], "unknown")
        with self.assertRaises(ValueError):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=package.bytes - 1)
        with self.assertRaises(PermissionError):
            await service.package(self.scope, "turn", manifest, boundary="resume", max_input_bytes=100000)
        manifest_path = objects.directory / manifest.digest[:2] / manifest.digest
        manifest_bytes = manifest_path.read_bytes()
        manifest_path.write_bytes(b"corrupt")
        with self.assertRaises(HTTPException):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        manifest_path.unlink()
        with self.assertRaises(HTTPException):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        manifest_path.write_bytes(manifest_bytes)
        blocked = await service.prepare(self.scope, "turn", requirements, {}, boundary="input")
        if facet["required"]:
            with self.assertRaises(ValueError):
                await service.package(self.scope, "turn", blocked, boundary="input", max_input_bytes=100000)
        else:
            optional_package = await service.package(
                self.scope, "turn", blocked, boundary="input", max_input_bytes=100000,
            )
            self.assertTrue(optional_package.content)
        optional = ContextRequirements.model_validate({**args, "facets": [{**facet, "required": False}]})
        with self.assertRaises(PermissionError):
            await service.prepare(self.scope, "wrong", optional, {}, boundary="input")
        altered_kind = replace(self.grant, kind="github")
        with (patch.object(self.service, "saved_source_credentials", new=AsyncMock()) as credentials,
              self.assertRaises(PermissionError)):
            await service.prepare(replace(self.scope, grants=[altered_kind]), "turn", optional, {}, boundary="input")
        credentials.assert_not_awaited()
        partial = await service.prepare(self.scope, "turn", optional, {}, boundary="input")
        result = await service.package(self.scope, "turn", partial, boundary="input", max_input_bytes=100000)
        self.assertEqual(json.loads(result.content)["manifest"]["status"], "partial")
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            original_auth_version = actor.auth_version
            actor.auth_version += 1
        with self.assertRaises(PermissionError):
            await service.package(self.scope, "turn", partial, boundary="input", max_input_bytes=100000)
        async with self.database.sessions.begin() as db:
            (await db.get(User, "actor")).auth_version = original_auth_version
        for change in ({"max_age_seconds": 0.000001}, {"refresh": "resume"},
                       {"limits": {**facet["limits"], "bytes": 1}},
                       {"limits": {**facet["limits"], "seconds": 0.0000001}}):
            limited = ContextRequirements.model_validate({**args, "facets": [{**facet, **change}]})
            incomplete = await service.prepare(self.scope, "turn", limited, {"file": ref}, boundary="input")
            if facet["required"]:
                with self.assertRaises(ValueError):
                    await service.package(self.scope, "turn", incomplete, boundary="input", max_input_bytes=100000)
            else:
                # An optional gap may be packaged; a combined budget refusal is
                # still valid because it bounds the whole collection.
                try:
                    packaged = await service.package(
                        self.scope, "turn", incomplete, boundary="input", max_input_bytes=100000,
                    )
                except ValueError:
                    pass
                else:
                    self.assertTrue(packaged.content)
        with self.assertRaises((PermissionError, HTTPException)):
            await service.package(self.scope, "wrong", manifest, boundary="input", max_input_bytes=100000)
        with self.assertRaises((PermissionError, HTTPException)):
            await service.package(replace(self.scope, actor_id="other"), "turn", manifest,
                                  boundary="input", max_input_bytes=100000)
        with self.assertRaises(PermissionError):
            await service.package(replace(self.scope, model="other"), "turn", manifest,
                                  boundary="input", max_input_bytes=100000)
        with self.assertRaises(HTTPException):
            await service.prepare(self.scope, "turn", requirements,
                                  {"file": ref.model_copy(update={"digest": "0" * 64})}, boundary="input")
        altered_grant = replace(self.grant, revision=self.grant.revision + 1)
        with self.assertRaises((PermissionError, HTTPException)):
            await service.package(replace(self.scope, grants=[altered_grant]), "turn", manifest,
                                  boundary="input", max_input_bytes=100000)
        async with self.database.sessions() as db:
            existing_count = len(list(await db.scalars(select(Artifact))))
        original_count = self.database.settings.source_turn_captures
        self.database.settings.source_turn_captures = existing_count
        changed = ContextRequirements.model_validate({**args, "facets": [{**facet, "max_age_seconds": 299}]})
        with self.assertRaises(ValueError):
            await service.prepare(self.scope, "turn", changed, {"file": ref}, boundary="input")
        self.database.settings.source_turn_captures = original_count
        with self.assertRaises(HTTPException):
            await ArtifactMaterialization(SimpleNamespace(database=self.database, objects=objects)).materialize(
                self.user, manifest.artifact_id)
        self.large_file = True
        self.database.settings.source_capture_bytes = 16384
        await self.service.execution.tool(self.scope, self.grant, "gitlab_context_read", args,
                                          host_invocation=self.identity("gitlab_context_read", args))
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact).where(Artifact.name == capture.name)))
        newer = next(item for item in rows if item.id != capture.id)
        newer_ref = ref.model_copy(update={"capture_id": newer.id, "digest": newer.digest})
        clipped = await service.prepare(self.scope, "turn", requirements, {"file": newer_ref}, boundary="input")
        self.assertEqual(json.loads(await objects.get(clipped.digest))["gaps"][0]["reason"], "retention")
        with self.assertRaises(ValueError):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        capture_path = objects.directory / capture.digest[:2] / capture.digest
        saved = capture_path.read_bytes()
        capture_path.write_bytes(b"corrupt")
        with self.assertRaises(HTTPException):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        capture_path.write_bytes(saved)
        capture_path.unlink()
        with self.assertRaises(HTTPException):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
        capture_path.write_bytes(saved)
        async with self.database.sessions() as db:
            count_before = len(list(await db.scalars(select(Artifact))))
        original_put = objects.put

        async def revoke_after_put(content):
            digest = await original_put(content)
            async with self.database.sessions.begin() as db:
                await db.execute(update(User).where(User.id == "actor").values(enabled=False))
            return digest

        with patch.object(objects, "put", side_effect=revoke_after_put), self.assertRaises((PermissionError, HTTPException)):
            await service.prepare(self.scope, "turn", changed, {"file": newer_ref}, boundary="input")
        async with self.database.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(Artifact)))), count_before)
        with self.assertRaises((PermissionError, HTTPException)):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)

    async def test_repository_file_context_release_freshness(self):
        from app.context_contracts import ContextRequirements
        from pydantic import TypeAdapter
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import AsyncSession

        from taskonaut.context.contracts import CaptureRef
        from taskonaut.context.preparation import ContextPreparation
        from taskonaut.contracts import PreparedTurn
        from taskonaut.models import Artifact
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore

        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = captures
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=self.scope, prompt="")))
        args = self.context_arguments()
        await self.service.execution.tool(self.scope, self.grant, "gitlab_context_read", args,
                                          host_invocation=self.identity("gitlab_context_read", args))
        async with self.database.sessions() as db:
            capture = (await db.scalars(select(Artifact))).one()
        ref = CaptureRef(turn_id="turn", run_id=self.scope.root_run_id, call_id="visit_1",
                         capture_id=capture.id, digest=capture.digest)
        facet = args["facets"][0]
        service = ContextPreparation(captures)
        manifests = []
        for required in (True, False):
            requirements = ContextRequirements.model_validate({**args, "facets": [{**facet, "required": required}]})
            manifest = await service.prepare(self.scope, "turn", requirements, {"file": ref}, boundary="input")
            manifests.append((requirements, manifest))
            self.assertIn("Привет", (await service.package(
                self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)).content)

        instant = datetime.now(UTC)

        class Clock(datetime):
            expired = False

            @classmethod
            def now(cls, tz=None):
                return instant + timedelta(seconds=600 if cls.expired else 0)

        original_authorize = service._authorize
        for required, (_, manifest) in zip((True, False), manifests, strict=True):
            with self.subTest(required=required):
                Clock.expired = False
                checks = 0

                async def authorize_then_expire(scope, input_id):
                    nonlocal checks
                    await original_authorize(scope, input_id)
                    checks += 1
                    if checks == 4:
                        Clock.expired = True

                with (patch("taskonaut.context.preparation.datetime", Clock),
                      patch.object(service, "_authorize", side_effect=authorize_then_expire),
                      self.assertRaisesRegex(ValueError, "refresh")):
                    await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
                self.assertEqual(checks, 4)

        Clock.expired = False
        requirements, manifest = manifests[0]
        original_get = AsyncSession.get

        async def get_then_expire(db, entity, ident, **kwargs):
            value = await original_get(db, entity, ident, **kwargs)
            if entity is Artifact and ident == manifest.artifact_id:
                Clock.expired = True
            return value

        with (patch("taskonaut.context.preparation.datetime", Clock),
              patch.object(AsyncSession, "get", get_then_expire),
              self.assertRaisesRegex(ValueError, "refresh")):
            await service.prepare(self.scope, "turn", requirements, {"file": ref}, boundary="input")
        self.assertTrue(Clock.expired)

        async with self.database.sessions() as db:
            count_before = len(list(await db.scalars(select(Artifact))))
        changed = ContextRequirements.model_validate({**args, "facets": [{**facet, "max_age_seconds": 299}]})
        Clock.expired = False
        original_execute = AsyncSession.execute

        async def count_then_expire(db, statement, *args, **kwargs):
            result = await original_execute(db, statement, *args, **kwargs)
            if "count(" in str(statement).lower() and "artifact" in str(statement).lower():
                Clock.expired = True
            return result

        with (patch("taskonaut.context.preparation.datetime", Clock),
              patch.object(AsyncSession, "execute", count_then_expire),
              self.assertRaisesRegex(ValueError, "refresh")):
            await service.prepare(self.scope, "turn", changed, {"file": ref}, boundary="input")
        self.assertTrue(Clock.expired)
        async with self.database.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(Artifact)))), count_before)
        self.assertEqual(len(self.calls), 3)

    async def test_repository_file_context_constituent_refusal(self):
        from app.capabilities import CapabilityDescriptor, descriptor_for

        original = descriptor_for("gitlab_repository_file")
        unknown = CapabilityDescriptor(original.provider, False, original.schema, original.description,
                                       operation=original.operation)
        args = self.context_arguments()
        with (patch("app.capabilities.descriptor_for", side_effect=lambda name: unknown
                    if name == original.operation else descriptor_for(name)),
              self.assertRaisesRegex(ToolFailed, "confirmed mechanical read")):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_context_read", args,
                                              host_invocation=self.identity("gitlab_context_read", args))
        self.assertEqual(self.calls, [])
        ctx = test_gitlab_account_authority.AccountAuthorityTests.call_context(self)
        with self.assertRaisesRegex(PermissionError, "deterministic visit"):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_context_read", args, ctx=ctx)
        self.assertEqual(self.calls, [])


class HostConnectorTests(HostInvocationChecks, RepositoryContextChecks, HostConnectorFixture):
    async def test_host_write_target_busy_is_graph_failure_before_reservation(self):
        from taskonaut.target_claims import TargetClaimBusy, TargetClaimRefused

        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)), \
                patch.object(self.database.graphs, "publication_commit_node", return_value=SimpleNamespace(id="commit")), \
                patch.object(self.database.graphs, "previous_outputs", new=AsyncMock(return_value={
                    "commit": {"id": "a" * 40, "branch": "feature", "project_id": "9876"},
                })), \
                patch.object(self.database, "authorize_goal_tool", new=AsyncMock(
                    side_effect=TargetClaimBusy("Another task holds this engineering target."))):
            result = await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(result.outcome, "failure")
        self.assertEqual(result.data, {"failure_reason": "target_busy"})
        self.assertEqual(self.calls, [])
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(Effect, self.effect_id()))

        args = self.write_args()
        with (
            patch.object(self.database, "authorize_goal_tool",
                         side_effect=TargetClaimRefused("The target claim inputs or effect changed.")),
            self.assertRaises(TargetClaimRefused),
        ):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args,
                                              host_invocation=self.identity("gitlab_create_merge_request", args))

    async def test_host_write_target_busy_does_not_mask_existing_reservation(self):
        from taskonaut.connector_effects import ConnectorBinding
        from taskonaut.effects import EffectReceipts
        from taskonaut.target_claims import TargetClaimBusy

        args = self.write_args()
        host = self.identity("gitlab_create_merge_request", args)
        binding = ConnectorBinding(scope=self.scope, operation="gitlab_create_merge_request", grant_id=self.grant.id,
                                   run_id=host.run_id, call_id=host.call_id, input_id=host.input_id)
        await EffectReceipts(self.database).reserve(self.scope, binding.effect_id(), host.tool_name, args,
                                                    connector=binding)
        with (
            patch.object(self.database, "authorize_goal_tool", side_effect=TargetClaimBusy("busy")),
            self.assertRaises(TargetClaimBusy),
        ):
            await self.service.execution.tool(self.scope, self.grant, binding.operation, args, host_invocation=host)
        async with self.database.sessions() as db:
            row = await db.get(Effect, binding.effect_id())
            self.assertEqual(row.state, "pending")
        self.assertEqual(self.calls, [])

    async def test_projects_capture_without_measured_observation_is_blocked(self):
        from app.context_contracts import ContextRequirements
        from pydantic import TypeAdapter
        from sqlalchemy import select

        from taskonaut.context.contracts import CaptureRef
        from taskonaut.context.preparation import ContextPreparation
        from taskonaut.contracts import PreparedTurn
        from taskonaut.models import Artifact
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore

        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = captures
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=self.scope, prompt="")))
        await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {},
                                          host_invocation=self.identity("gitlab_projects", {}))
        async with self.database.sessions() as db:
            capture = (await db.scalars(select(Artifact))).one()
        ref = CaptureRef(turn_id="turn", run_id=self.scope.root_run_id, call_id="visit_1",
                         capture_id=capture.id, digest=capture.digest)
        limits = {"requests": 1, "pages": 1, "items": 10, "bytes": 100000, "seconds": 60}
        requirements = ContextRequirements.model_validate({"facets": [{"name": "projects",
            "operation": "gitlab_projects", "arguments": {"search": ""}, "required": True, "max_age_seconds": 300,
            "refresh": "input", "limits": limits}], "limits": limits, "native_input_bytes": 100000})
        service = ContextPreparation(captures)
        manifest = await service.prepare(self.scope, "turn", requirements, {"projects": ref}, boundary="input")
        saved = json.loads(await objects.get(manifest.digest))
        self.assertEqual((saved["status"], saved["gaps"][0]["reason"]), ("blocked", "coverage"))
        with self.assertRaises(ValueError):
            await service.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)

    async def test_host_revocation_denies_before_provider_io(self):
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=False))
        args = {}
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", args,
                                              host_invocation=self.identity("gitlab_projects", args))
        self.assertEqual(self.calls, [])

    async def test_parallel_transport_checks_do_not_race_one_write_claim(self):
        execution = self.service.execution
        authorize = execution._authorize
        call = Connectors.call
        checking = False

        async def verify(*args, **kwargs):
            nonlocal checking
            self.assertFalse(checking, "overlapping renewals of the same claim")
            checking = True
            try:
                return await authorize(*args, **kwargs)
            finally:
                checking = False

        async def concurrent_requests(bound, *args, **kwargs):
            check = published_dispatch_authorization()
            assert check is not None
            before = checked.await_count
            await asyncio.gather(check(), check())
            self.assertEqual(checked.await_count, before + 2)
            return await call(bound, *args, **kwargs)

        args = self.write_args()
        name = "gitlab_create_merge_request"
        with patch.object(execution, "_authorize", side_effect=verify) as checked, patch.object(
            Connectors, "call", concurrent_requests,
        ):
            await execution.tool(self.scope, self.grant, name, args, host_invocation=self.identity(name, args))
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_write_retained_without_replay(self):
        self.database.settings.public_url = "https://taskonaut.example.test"
        args = {**self.write_args(), "description": "Original description."}
        identity = self.identity("gitlab_create_merge_request", args)
        first = await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        effect_id = self.effect_id()
        description = "Taskonaut: [session](<https://taskonaut.example.test/#session>) · turn `turn`\n\nOriginal description."
        async with self.database.sessions() as db:
            evidence = load_evidence(self.database, await db.get(Effect, effect_id))
            self.assertEqual(evidence.host_result, {"value": first})
            self.assertEqual(evidence.dispatch.payload["description"], description)
        self.assertEqual(first["description"], description)
        repeated = await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        self.assertEqual(first, repeated)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_recover_write_only_reads_confirmed_receipt(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        result = await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        before = len(self.calls)
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              patch.object(self.service, "bot_token", new=AsyncMock(side_effect=AssertionError("bot"))),
              patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector")))):
            recovered = await self.service.execution.recover_host_result(
                self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        self.assertEqual(recovered, result)
        self.assertEqual(len(self.calls), before)

    async def test_host_recover_write_missing_receipt_never_dispatches(self):
        args = self.write_args()
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector"))),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(
                self.scope, self.grant, "gitlab_create_merge_request", args,
                host_invocation=self.identity("gitlab_create_merge_request", args))
        self.assertEqual(self.calls, [])

    async def test_host_recover_write_requires_confirmed_row_and_observation(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, self.effect_id())
            row.state = "pending"
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_create_merge_request", args,
                                                              host_invocation=identity)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, self.effect_id())
            evidence = load_evidence(self.database, row)
            evidence.observations = []
            row.state = "confirmed"
            row.resolution = self.database.security.seal(evidence.model_dump_json())
        with self.assertRaises(ToolFailed):
            await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_create_merge_request", args,
                                                              host_invocation=identity)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_recover_write_changed_identity_grant_or_guidance_denied(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        before = len(self.calls)
        changed = self.write_args(title="Changed")
        with patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))):
            for grant, request, host in (
                (self.grant, args, replace(identity, call_id="visit_2")),
                (self.grant, changed, replace(identity, arguments=changed)),
                (replace(self.grant, id="other"), args, identity),
            ):
                with self.assertRaises((PermissionError, ToolFailed)):
                    await self.service.execution.recover_host_result(self.scope, grant, "gitlab_create_merge_request", request,
                                                                      host_invocation=host)
            with (patch.object(self.database.goals, "acceptance_input_frontier", new=AsyncMock(return_value="new")),
                  self.assertRaises(PermissionError)):
                await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_create_merge_request", args,
                                                                  host_invocation=identity)
        self.assertEqual(len(self.calls), before)

    async def test_host_recover_read_refuses_without_provider_io(self):
        args = {}
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_projects", args,
                host_invocation=self.identity("gitlab_projects", args))
        self.assertEqual(self.calls, [])

    async def test_host_confirmed_without_result_refuses_replay(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        effect_id = self.effect_id()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            evidence = load_evidence(self.database, row)
            evidence.host_result = None
            row.resolution = self.database.security.seal(evidence.model_dump_json())
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector"))),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_create_merge_request", args,
                                                              host_invocation=identity)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_retains_redacted_result(self):
        secret = "sensitive-host-value"
        self.database.settings.gateway_key = SecretStr(secret)
        args = self.write_args(title=secret)
        identity = self.identity("gitlab_create_merge_request", args)
        first = await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        effect_id = self.effect_id()
        async with self.database.sessions() as db:
            evidence = load_evidence(self.database, await db.get(Effect, effect_id))
            self.assertNotIn(secret, json.dumps(evidence.host_result))
        repeated = await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        self.assertEqual(first, repeated)
        self.assertNotIn(secret, json.dumps(first))
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_changed_original_request_refuses_replay(self):
        args = self.write_args()
        await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args,
                                          host_invocation=self.identity("gitlab_create_merge_request", args))
        changed = self.write_args(title="Changed")
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", changed,
                                              host_invocation=self.identity("gitlab_create_merge_request", changed))
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_oversized_result_refuses_replay(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        with (patch("taskonaut.presentation.redact", return_value="x" * (256 * 1024 + 1)),
              self.assertRaises(ToolFailed)):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    async def test_host_guidance_frontier_fences_before_io(self):
        args = {}
        with (patch.object(self.database.goals, "acceptance_input_frontier", new=AsyncMock(return_value="new-input")),
              self.assertRaises(PermissionError)):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", args,
                                              host_invocation=self.identity("gitlab_projects", args))
        self.assertEqual(self.calls, [])

    async def test_host_graph_grant_mismatch_fences_before_io(self):
        args = {}
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", args,
                                              host_invocation=self.identity("gitlab_projects", args))
        self.assertEqual(self.calls, [])

    async def test_host_uncertain_write_never_replays(self):
        args = self.write_args()
        identity = self.identity("gitlab_create_merge_request", args)
        self.lose_ack = True
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_create_merge_request", args, host_invocation=identity)
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector"))),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(self.scope, self.grant, "gitlab_create_merge_request", args,
                                                              host_invocation=identity)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)


class DeliveryCiOwnerChecksTests(HostConnectorFixture):
    fixture_operation = "gitlab_merge_request_ci"
    SHA = "a" * 40
    SOURCE = "feat/ci"
    MR_REF = "refs/merge-requests/33/head"
    PIPELINE_ID = 100

    async def install_delivery_contract(self, **overrides):
        from taskonaut.acceptance_contracts import AdvisoryCIPolicy, DeliveryAcceptancePolicy
        from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
        from taskonaut.goal_models import Goal, GoalTurn

        fields = {
            "grant_id": self.grant.id, "project_id": "9876", "target_branch": "main",
            "extra_required_checks": ("sealed-extra", "deploy-extra"),
            "advisory_ci": AdvisoryCIPolicy(),
        }
        fields.update(overrides)
        policy = DeliveryAcceptancePolicy(**fields)
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=(f"grant:{self.grant.id}",), allowed_effects=("read",),
            deadline=None, acceptance_phase="source", acceptance_policy=policy,
        )
        snapshot = GoalContractSnapshot(
            generation=1, session_id="session", objective="Check delivery CI", terms=terms,
        )
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=1,
                objective=self.database.security.seal("Check delivery CI"), status="active", generation=1,
                model="test", connections=json.dumps([self.grant.id]), grants_key=self.scope.grants_key,
                contract_terms=self.database.security.seal(terms.model_dump_json()),
            ))
            db.add(GoalTurn(
                turn_id="turn", session_id="session", generation=1,
                contract_snapshot=self.database.security.seal(snapshot.model_dump_json()),
            ))
        self.scope = replace(self.scope, goal_generation=1, goal_contract=snapshot)
        return policy

    def install_ci_route(self, jobs, triggers, *, pipeline_status="success"):
        sha, source, ref = self.SHA, self.SOURCE, self.MR_REF
        pipeline_value = {
            "id": self.PIPELINE_ID, "project_id": 9876, "sha": sha, "ref": ref,
            "source": "merge_request_event", "status": pipeline_status,
            "web_url": "https://git.example.test/pipelines/100",
            "updated_at": "2026-01-02T01:00:00+00:00",
        }
        merge_request = {
            "id": 71, "iid": 33, "project_id": 9876, "source_project_id": 9876,
            "target_project_id": 9876, "state": "opened", "sha": sha,
            "source_branch": source, "target_branch": "main", "head_pipeline": pipeline_value,
        }

        def route(path, request):
            if path == f"/projects/9876/repository/commits/{source}":
                return httpx.Response(200, json={"id": sha})
            if path == "/projects/9876/pipelines":
                return httpx.Response(200, json=[pipeline_value], headers={"x-next-page": ""})
            if path == f"/projects/9876/pipelines/{self.PIPELINE_ID}":
                return httpx.Response(200, json=pipeline_value)
            if path == f"/projects/9876/pipelines/{self.PIPELINE_ID}/jobs":
                return httpx.Response(200, json=jobs, headers={"x-next-page": ""})
            if path == f"/projects/9876/pipelines/{self.PIPELINE_ID}/trigger_jobs":
                return httpx.Response(200, json=triggers, headers={"x-next-page": ""})
            if path == "/projects/9876/merge_requests/33":
                return httpx.Response(200, json=merge_request)
            return None

        self.ci_route = route

    def ci_check(self, identifier, name, status, *, allow_failure=True, downstream=None, bridge=False):
        row = {
            "id": identifier, "name": name, "stage": "deploy" if bridge else "test", "status": status,
            "allow_failure": allow_failure, "started_at": "2026-01-02T00:00:00+00:00",
            "finished_at": "2026-01-02T00:01:00+00:00",
            "pipeline": {"id": self.PIPELINE_ID, "project_id": 9876, "sha": self.SHA, "ref": self.MR_REF},
        }
        if bridge:
            row["downstream_pipeline"] = downstream
        return row

    async def read_ci(self):
        args = self.ci_arguments()
        return await self.service.execution.tool(
            self.scope, self.grant, "gitlab_merge_request_ci", args,
            host_invocation=self.identity("gitlab_merge_request_ci", args),
        )

    async def test_owner_checks_ready_success_reaches_deterministic_and_wait_predicate(self):
        jobs = [
            self.ci_check(1, "sealed-extra", "success"),
            self.ci_check(2, "unrelated-advisory", "failed"),
        ]
        triggers = [self.ci_check(
            3, "deploy-extra", "success", bridge=True,
            downstream={"id": 101, "project_id": 9876, "sha": self.SHA, "ref": self.MR_REF, "status": "success"},
        )]
        self.install_ci_route(jobs, triggers)
        await self.install_delivery_contract()
        result = await self.read_ci()
        self.assertIs(result["owner_checks_ready"], True)
        self.assertEqual(
            (result["state"], result["complete"], result["pipeline"]["id"]),
            ("advisory_only", True, self.PIPELINE_ID),
        )
        self.assertEqual(result["required"], [])
        self.assertEqual(
            [(row["name"], row["status"], row["allow_failure"]) for row in result["advisory"]],
            [("sealed-extra", "success", True), ("unrelated-advisory", "failed", True),
             ("deploy-extra", "success", True)],
        )
        self.assertEqual(
            result["job_states"],
            {"sealed-extra": {"id": 1, "status": "success"},
             "unrelated-advisory": {"id": 2, "status": "failed"}},
        )
        self.assertIs(result["advisory_clear"], False)

        node = DeterministicNode(
            id="ci", label="CI", operation="gitlab_merge_request_ci", grant_id=self.grant.id,
            inputs={key: LiteralBinding(value=value) for key, value in self.ci_arguments().items()},
            outputs=("state", "complete", "owner_checks_ready"), outcomes=("success",),
        )
        projected = self.database.graphs.deterministic_result(node, result)
        self.assertEqual(projected.outcome, "success")
        self.assertEqual(projected.data, result)
        from taskonaut.agent_graph_predicates import evaluate_predicate

        self.assertTrue(evaluate_predicate(
            'result["owner_checks_ready"] is True and result["complete"] is True '
            'and result["state"] == "advisory_only"',
            {"result": result},
        ))

    async def test_owner_checks_ready_named_failure_on_successful_pipeline_is_false(self):
        jobs = [
            {**self.ci_check(1, "sealed-extra", "failed"), "failure_reason": "script_failure"},
            self.ci_check(2, "unrelated-advisory", "success"),
        ]
        triggers = [self.ci_check(
            3, "deploy-extra", "success", bridge=True,
            downstream={"id": 101, "project_id": 9876, "sha": self.SHA, "ref": self.MR_REF, "status": "success"},
        )]
        self.install_ci_route(jobs, triggers)
        await self.install_delivery_contract()
        result = await self.read_ci()
        self.assertEqual(
            (result["state"], result["complete"], result["owner_checks_ready"]),
            ("advisory_only", True, False),
        )
        self.assertEqual(result["required"], [])
        self.assertEqual(result["failed_required_job_ids"], [1])
        self.assertIs(result["advisory_clear"], False)
        self.assertEqual(
            [(row["name"], row["status"]) for row in result["advisory"]],
            [("sealed-extra", "failed"), ("unrelated-advisory", "success"),
             ("deploy-extra", "success")],
        )
        from taskonaut.agent_graph_predicates import evaluate_predicate

        self.assertFalse(evaluate_predicate(
            'result["owner_checks_ready"] is True', {"result": result},
        ))

    async def test_only_required_script_failures_are_repairable(self):
        jobs = [
            {**self.ci_check(1, "sealed-extra", "failed"), "failure_reason": "runner_system_failure"},
            {**self.ci_check(2, "unrelated", "failed"), "failure_reason": "script_failure"},
        ]
        self.install_ci_route(jobs, [])
        await self.install_delivery_contract(extra_required_checks=("sealed-extra",))
        result = await self.read_ci()
        self.assertFalse(result["owner_checks_ready"])
        self.assertEqual(result["failed_required_job_ids"], [])

    async def test_owner_checks_ready_missing_named_check_is_false(self):
        jobs = [{**self.ci_check(1, "sealed-extra", "failed"), "failure_reason": "script_failure"}]
        triggers = [self.ci_check(
            3, "deploy-extra", "success", bridge=True,
            downstream={"id": 101, "project_id": 9876, "sha": self.SHA, "ref": self.MR_REF, "status": "failed"},
        )]
        self.install_ci_route(jobs, triggers)
        await self.install_delivery_contract(extra_required_checks=("sealed-extra", "missing-extra"))
        result = await self.read_ci()
        self.assertEqual(result["failed_required_job_ids"], [])
        self.assertEqual((result["state"], result["complete"], result["owner_checks_ready"]),
                         ("advisory_only", True, False))

    async def test_owner_checks_ready_requires_applicable_bound_delivery_policy(self):
        jobs = [self.ci_check(1, "sealed-extra", "success")]
        triggers = [self.ci_check(
            2, "deploy-extra", "success", bridge=True,
            downstream={"id": 101, "project_id": 9876, "sha": self.SHA, "ref": self.MR_REF, "status": "success"},
        )]
        self.install_ci_route(jobs, triggers)
        ordinary = await self.read_ci()
        self.assertEqual((ordinary["state"], ordinary["complete"], ordinary["owner_checks_ready"]),
                         ("advisory_only", True, False))
        await self.install_delivery_contract(target_branch="other")
        mismatched = await self.read_ci()
        self.assertEqual((mismatched["state"], mismatched["complete"], mismatched["owner_checks_ready"]),
                         ("advisory_only", True, False))

    async def test_empty_owner_checks_policy_is_ready_for_exact_target_even_failed_ci(self):
        jobs = [
            self.ci_check(1, "required-failed", "failed", allow_failure=False),
            self.ci_check(2, "advisory-failed", "failed", allow_failure=True),
        ]
        self.install_ci_route(jobs, [], pipeline_status="failed")
        await self.install_delivery_contract(extra_required_checks=(), advisory_ci=None)
        result = await self.read_ci()
        self.assertEqual((result["state"], result["complete"], result["owner_checks_ready"]),
                         ("failed", True, True))
        self.assertEqual(result["pipeline"]["status"], "failed")
        self.assertEqual([row["name"] for row in result["required"]], ["required-failed"])
        self.assertEqual([row["name"] for row in result["advisory"]], ["advisory-failed"])
        self.assertIs(result["advisory_clear"], False)

    async def test_empty_owner_checks_policy_is_false_on_mismatched_target(self):
        jobs = [self.ci_check(1, "required-ok", "success", allow_failure=False)]
        self.install_ci_route(jobs, [])
        await self.install_delivery_contract(
            extra_required_checks=(), advisory_ci=None, target_branch="other",
        )
        result = await self.read_ci()
        self.assertEqual((result["state"], result["complete"], result["owner_checks_ready"]),
                         ("ready", True, False))
