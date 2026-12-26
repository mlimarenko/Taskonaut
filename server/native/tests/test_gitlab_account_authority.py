"""Connected-account grants survive new projects and fence durable GitLab writes."""

import asyncio
import json
import secrets
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connection_authority import set_policy
from app.db import Store
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from native.tests.connection_instances import catalog_grants, connect, enroll, seed_instance
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition

from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy, GitAcceptancePolicy
from taskonaut.acceptance_service import AcceptanceService
from taskonaut.api_views import ConnectionView
from taskonaut.connector_effects import load_evidence, reconcile_effect
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.effects import EffectReceipts, effect_id
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goals import Goals
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.product_connections import ProductConnections, routes
from taskonaut.security import Security
from taskonaut.settings import Settings

GITLAB = "10000000-0000-4000-8000-000000000001"
YOUTRACK = "10000000-0000-4000-8000-000000000002"
IRONRAG = "10000000-0000-4000-8000-000000000003"
SLACK = "10000000-0000-4000-8000-000000000004"
NAMES = {
    "gitlab": "GitLab account", "youtrack": "Projects",
    "ironrag": "Libraries", "slack": "Workspace",
}


class AccountAuthorityFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self, *, pin_generic_api=True):
        from app.capabilities import CapabilityDescriptor
        from app.connectors import TOOLS

        # These cases exercise account binding and method preservation. The
        # generic API tools stay unclassified in production, so pin their
        # fixture classification and restore it after each case. Capability
        # refusal cases keep the production classification.
        pin_generic = (
            pin_generic_api
            and "unknown_and_inference" not in self._testMethodName
            and "refusal_preserves" not in self._testMethodName
        )
        operations = (
            ("gitlab_api_read", "gitlab_api_write") if pin_generic else ()
        )
        for operation in operations:
            original = TOOLS[operation]
            TOOLS[operation] = CapabilityDescriptor(
                original[0], original[1], original[2], original[3],
                operation=operation, remote_inference=False,
            )
            self.addCleanup(TOOLS.__setitem__, operation, original)
        directory = tempfile.TemporaryDirectory(prefix="gitlab-account-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.store = Store(self.directory)
        # One explicit synthetic gateway catalog for every consumer of this
        # factory: no gateway request, no static catalogue and no bare-ID
        # discovery. Model identity, roles and transport are declared here only.
        settings = Settings(
            _env_file=None, data_dir=self.directory,
            database_url=f"sqlite+aiosqlite:///{self.store.path}",
            product_mode="standalone", database_schema="", default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
        )
        settings.provision_models(("test",))
        self.database = Database(settings, security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        def require(_request, *, mutation=False, admin=False):
            return {"id": "operator", "role": "admin"}

        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(), require=require,
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        identity = SimpleNamespace(
            schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock(),
        )
        product = SimpleNamespace(store_proxy=self.store, security=source_security,
                                  settings=source_settings, identity=identity)
        self.service = ProductConnections(product, self.database)
        self.database.product_connections = self.service
        self.credential = secrets.token_urlsafe(32)
        self.saved = {"base_url": "https://git.example.test/installation", "account_scope": "full",
                      "token": self.credential, "kind": "personal"}
        self.gitlab = seed_instance(self.store, "gitlab", GITLAB, NAMES["gitlab"])
        self.youtrack = seed_instance(self.store, "youtrack", YOUTRACK, NAMES["youtrack"])
        self.ironrag = seed_instance(self.store, "ironrag", IRONRAG, NAMES["ironrag"])
        self.slack = seed_instance(self.store, "slack", SLACK, NAMES["slack"])
        connect(self.store, self.service.security, self.gitlab, self.saved, "Connected GitLab account")
        self.grant, = await catalog_grants(self.service, "actor", self.gitlab)
        self.scope = RunScope("session", "turn", "actor", "test", grants=[self.grant])
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private",
                           status="running", active_turn="turn", workspace_scope=self.scope.workspace_key))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="test", status="running",
                        request_key="request", request_fingerprint="request", prompt="test", workflow_id="turn",
                        connections=json.dumps([self.grant.id])))
        self.calls = []
        self.projects = {}
        self.variable_value = None
        self.lose_ack = False
        self.forbidden = False
        original_client = httpx.AsyncClient

        def respond(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            self.assertEqual(request.url.host, "git.example.test")
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            self.assertNotIn("Authorization", request.headers)
            path = request.url.path.removeprefix("/installation/api/v4")
            if self.forbidden:
                return httpx.Response(403, json={"message": self.credential})
            if path == "/user":
                return httpx.Response(200, json={"id": 918, "username": "connected-person", "name": "Selected account"})
            if path == "/projects" and request.method == "GET":
                return httpx.Response(200, json=list(self.projects.values()), headers={"x-next-page": ""})
            if path == "/projects" and request.method == "POST":
                body = json.loads(request.content)
                project = {"id": 9876, "name": body["name"], "path": body.get("path", "fresh")}
                self.projects[9876] = project
                if self.lose_ack:
                    raise httpx.ReadTimeout("Synthetic lost acknowledgement", request=request)
                return httpx.Response(201, json=project)
            if path == "/projects/9876" and request.method == "GET":
                return httpx.Response(200, json=self.projects.get(9876, {"id": 9876, "name": "Accessible later"}))
            if path == "/projects/9876/variables" and request.method == "POST":
                body = json.loads(request.content)
                self.variable_value = body["value"]
                return httpx.Response(201, json={"key": body["key"], "value": body["value"]})
            if path == "/user/preferences" and request.method == "PATCH":
                return httpx.Response(200, json={"theme_id": 3})
            if path == "/projects/9876" and request.method == "DELETE":
                return httpx.Response(202, json={"message": "Accepted"})
            raise AssertionError(f"Unexpected synthetic GitLab request: {request.method} {path}")

        transport = httpx.MockTransport(respond)
        self.client_patch = patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: original_client(transport=transport, **kw))
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.original_client = original_client

    def call_context(self, call_id="call", *, scope=None):
        return SimpleNamespace(deps=scope if scope is not None else self.scope, run_id="run", tool_call_id=call_id,
                               metadata={"taskonaut_input_id": "turn"})

    async def write(self, args, *, call_id="call"):
        ctx = self.call_context(call_id)
        name = f"gitlab_{self.grant.id[:8]}_api_write"
        call = ToolCallPart(name, args, tool_call_id=call_id)
        definition = ToolDefinition(name=name, metadata={
            "annotations": {"readOnlyHint": False},
            "taskonaut_connection": {"operation": "gitlab_api_write", "grant_id": self.grant.id},
        })
        await EffectReceipts(self.database).before_tool_execute(ctx, call=call, tool_def=definition, args=args)
        return await self.service.execution.tool(self.scope, self.grant, "gitlab_api_write", args, ctx=ctx)


class DeliveryProjectContractTests(AccountAuthorityFixture):
    def delivery(
        self, *, grants=None, project_id="9876", effects=("read", "write", "publish", "deploy", "delete"),
    ):
        grants = grants if grants is not None else [self.grant]
        policy = DeliveryAcceptancePolicy(
            grant_id=self.grant.id, project_id=project_id, target_branch="main",
        )
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=tuple(f"grant:{grant.id}" for grant in grants),
            allowed_effects=effects, deadline=None, acceptance_phase="source", acceptance_policy=policy,
        )
        Goals.bind_targets(terms, "session", grants)
        scope = replace(
            self.scope, grants=grants,
            goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Deliver the change", terms=terms,
            ),
        )
        return scope, terms, grants

    def commit(self, project_id="9876"):
        return {
            "project_id": project_id, "start_sha": "a" * 40,
            "commit_message": "Implement the change", "actions": [],
        }

    async def test_delivery_mutation_matches_policy_grant_and_project(self):
        scope, _terms, grants = self.delivery()
        commit = self.commit()
        admitted = Goals.authorize_tool(
            scope, "gitlab_create_commit", commit, grants, grant_id=self.grant.id,
        )
        self.assertEqual((admitted.target, admitted.effect), (f"grant:{self.grant.id}", "write"))
        numeric = Goals.authorize_tool(
            scope, "gitlab_create_commit", self.commit(9876), grants, grant_id=self.grant.id,
        )
        self.assertEqual(numeric.target, f"grant:{self.grant.id}")
        merge_request = {
            "project_id": "9876", "source_branch": "taskonaut/change",
            "target_branch": "main", "title": "Deliver change",
        }
        self.assertEqual(
            Goals.authorize_tool(
                scope, "gitlab_create_merge_request", merge_request, grants,
                grant_id=self.grant.id,
            ).effect,
            "publish",
        )

    async def test_delivery_rejects_opaque_api_write_for_sealed_project(self):
        scope, _terms, grants = self.delivery()
        for args in (
            {"method": "POST", "path": "/projects/9876/repository/commits"},
            {
                "method": "POST", "path": "/projects/9876/issues/1/move",
                "body": {"to_project_id": "9877"},
            },
        ):
            with self.subTest(args=args), self.assertRaisesRegex(
                PermissionError, "opaque gitlab_api_write",
            ):
                Goals.authorize_tool(
                    scope, "gitlab_api_write", args, grants, grant_id=self.grant.id,
                )

    async def test_delivery_mutation_rejects_another_project_or_grant(self):
        other = replace(self.grant, id="other-gitlab", revision=2)
        scope, _terms, grants = self.delivery(grants=[self.grant, other])
        for project_id in ("9877", "group/project", "09876"):
            with self.subTest(project_id=project_id), self.assertRaisesRegex(
                PermissionError, "selected grant and exact numeric project",
            ):
                Goals.authorize_tool(
                    scope, "gitlab_create_commit", self.commit(project_id), grants,
                    grant_id=self.grant.id,
                )
        with self.assertRaisesRegex(PermissionError, "selected grant and exact numeric project"):
            Goals.authorize_tool(
                scope, "gitlab_create_merge_request", {
                    "project_id": "9877", "source_branch": "taskonaut/change",
                    "target_branch": "main", "title": "Deliver change",
                }, grants, grant_id=self.grant.id,
            )
        with self.assertRaisesRegex(PermissionError, "selected grant and exact numeric project"):
            Goals.authorize_tool(
                scope, "gitlab_create_commit", self.commit(), grants, grant_id=other.id,
            )

    async def test_delivery_mutation_requires_an_explicit_numeric_project(self):
        scope, _terms, grants = self.delivery()
        missing = {"start_sha": "a" * 40, "commit_message": "Implement", "actions": []}
        for args in (missing, {**missing, "project_id": None}, {**missing, "project_id": ""}):
            with self.subTest(args=args), self.assertRaisesRegex(
                PermissionError, "selected grant and exact numeric project",
            ):
                Goals.authorize_tool(
                    scope, "gitlab_create_commit", args, grants, grant_id=self.grant.id,
                )

    async def test_delivery_preserves_reads_other_policies_and_continuation(self):
        scope, _terms, grants = self.delivery()
        self.assertEqual(
            Goals.authorize_tool(
                scope, "gitlab_project", {"project_id": "9999"}, grants, grant_id=self.grant.id,
            ).effect,
            "read",
        )
        self.assertEqual(
            Goals.authorize_tool(
                scope, "gitlab_api_read", {"path": "/projects/9999"}, grants, grant_id=self.grant.id,
            ).effect,
            "read",
        )
        args = {
            "project_id": "9876", "iid": 7, "sha": "a" * 40, "ref": "taskonaut/change",
            "source": "merge_request_event", "pipeline_id": 11, "target_branch": "main",
        }
        self.assertEqual(
            Goals.authorize_tool(
                scope, "gitlab_merge_merge_request", args, grants,
                grant_id=self.grant.id, continuation=True,
            ).effect,
            "publish",
        )
        with self.assertRaisesRegex(PermissionError, "verified host continuation"):
            Goals.authorize_tool(
                scope, "gitlab_merge_merge_request", args, grants, grant_id=self.grant.id,
            )
        policy = GitAcceptancePolicy(
            grant_id=self.grant.id, project_id="9876", ref="main", pipeline_source="push",
        )
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=(f"grant:{self.grant.id}",),
            allowed_effects=("read", "write", "publish", "deploy", "delete"),
            deadline=None, acceptance_phase="source", acceptance_policy=policy,
        )
        Goals.bind_targets(terms, "session", grants)
        other = replace(
            scope, goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Create a project", terms=terms,
            ),
        )
        Goals.authorize_tool(
            other, "gitlab_api_write", {"method": "POST", "path": "/projects"}, grants,
            grant_id=self.grant.id,
        )
        plain = replace(
            scope, goal_contract=scope.goal_contract.model_copy(update={"terms": terms.model_copy(
                update={"acceptance_policy": None},
            )}),
        )
        Goals.authorize_tool(
            plain, "gitlab_api_write", {"method": "POST", "path": "/projects"}, grants,
            grant_id=self.grant.id,
        )


class AccountAuthorityTests(AccountAuthorityFixture):
    async def test_http_consent_is_required_and_old_project_scope_is_refused(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        async with self.original_client(transport=httpx.ASGITransport(app=app), base_url="https://taskonaut.example.test") as client:
            for extra in ({}, {"project_ids": ["7"]}, {"account_scope": "full", "project_ids": ["7"]},
                          {"account_scope": "full", "project_ids": None}, {"account_scope": "finite"}):
                with self.subTest(extra=extra):
                    response = await enroll(client, self.gitlab, {
                        "base_url": self.saved["base_url"], "token": self.credential, **extra,
                    })
                    self.assertEqual(response.status_code, 422)
            self.assertEqual(self.calls, [])
            response = await enroll(client, self.gitlab, {
                "base_url": self.saved["base_url"], "account_scope": "full", "token": self.credential,
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("connected-person", response.json()["label"])
            self.assertNotIn(self.credential, response.text)
            self.assertEqual([path for _, path, _ in self.calls], ["/installation/api/v4/user"])
            # YouTrack has its own account-wide form, covered where it belongs.
            # Every other provider refuses a bare account-scope body, and a body
            # that mixes account and finite scope is refused for all of them.
            for instance, provider, extra in ((self.ironrag, "ironrag", {}), (self.slack, "slack", {}),
                                              (self.youtrack, "youtrack", {"project_ids": ["0-1"]})):
                response = await enroll(client, instance, {
                    "base_url": f"https://{provider}.example.test", "token": self.credential,
                    "account_scope": "full", **extra,
                })
                self.assertEqual(response.status_code, 422)

    async def test_legacy_saved_consent_produces_no_grant_and_explicit_reconnect_state(self):
        connect(self.store, self.service.security, self.gitlab,
                {"base_url": self.saved["base_url"], "project_ids": ["7"],
                 "token": self.credential}, "Old finite scope")
        with self.assertRaises(HTTPException) as caught:
            await self.service.resolve_grants("actor", ["gitlab"])
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [])
        account = next(row for row in self.service.connectors.list() if row["id"] == self.gitlab)
        self.assertTrue(account["reconnect_required"])
        self.assertIsNone(account["account_scope"])
        self.assertEqual(self.calls, [])

    async def test_absent_account_never_selects_another_credential(self):
        self.store.execute("DELETE FROM connection_audit WHERE instance_id=?", (self.gitlab,))
        self.store.execute("DELETE FROM connections WHERE instance_id=?", (self.gitlab,))
        for selection in (self.grant.id, "gitlab"):
            with self.subTest(selection=selection):
                with self.assertRaises(HTTPException) as caught:
                    await self.service.resolve_grants("actor", [selection])
                self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [])
        self.assertEqual(self.calls, [])

    async def test_other_providers_keep_their_finite_scope_contracts(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        cases = (
            (self.youtrack, "youtrack", {"project_ids": ["0-1", "0-2"]}),
            (self.ironrag, "ironrag", {"library_refs": ["team/docs", "team/code"]}),
        )
        with patch.object(self.service.connectors, "verify", new=AsyncMock(return_value="Synthetic provider")):
            async with self.original_client(transport=httpx.ASGITransport(app=app), base_url="https://taskonaut.example.test") as client:
                for instance, provider, scope in cases:
                    response = await enroll(client, instance, {
                        "base_url": f"https://{provider}.example.test", "token": self.credential, **scope,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    saved = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (instance,))[0]
                    value = json.loads(self.service.security.decrypt(saved["encrypted"]))
                    self.assertNotIn("account_scope", value)
                    for key, expected in scope.items():
                        self.assertEqual(value[key], sorted(expected))
        youtrack = await catalog_grants(self.service, "actor", self.youtrack)
        self.assertEqual({g.policy["product"]["project_id"] for g in youtrack}, {"0-1", "0-2"})
        ironrag = await catalog_grants(self.service, "actor", self.ironrag)
        self.assertEqual({g.policy["product"]["library_ref"] for g in ironrag}, {"team/docs", "team/code"})
        editor = [ConnectionView.model_validate(row) for row in await self.service.catalog(
            "actor", shared_session=True, agent_catalog=True,
        ) if row["instance_id"] == self.ironrag]
        token, = [item for item in editor if item.mcp_operation]
        self.assertEqual(token.agent_operations, ["ironrag_mcp"])
        self.assertEqual({item.id for item in editor if not item.mcp_operation}, {g.id for g in ironrag})
        resolved, = await self.service.resolve_grants("actor", [token.id], shared_session=True)
        self.assertEqual(await self.service.instance_id_for_grant(resolved), self.ironrag)
        self.assertEqual(resolved.policy["product"]["account_scope"], "full")
        self.assertTrue(all("ironrag_mcp" not in item.available_operations for item in editor if item.id != token.id))
        with patch.object(self.service.connectors.ironrag, "tool_names", new=AsyncMock(return_value=["server_tool"])):
            self.assertEqual(await self.service.mcp_tool_names(resolved, authorize=AsyncMock()), ["server_tool"])
        self.assertEqual(self.calls, [])

    async def test_new_project_and_enumeration_keep_one_account_and_workspace_domain(self):
        key = self.scope.workspace_key
        await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", {"path": "/user"}, ctx=self.call_context("read-user"))
        await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", {"path": "/projects"}, ctx=self.call_context("read-projects"))
        await self.write({"method": "POST", "path": "/projects", "body": {"name": "Created from zero", "path": "fresh"}})
        await self.service.execution.tool(self.scope, self.grant, "gitlab_project", {"project_id": "9876"}, ctx=self.call_context("read-project"))
        await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", {"path": "/projects"}, ctx=self.call_context("read-projects-after"))
        grants = await catalog_grants(self.service, "actor", self.gitlab)
        self.assertEqual(grants, [self.grant])
        self.assertEqual(replace(self.scope, grants=grants, session_id="another", turn_id="another").workspace_key, key)
        self.assertNotEqual(replace(self.scope, actor_id="other").workspace_key, key)
        self.assertNotIn("project_id", self.grant.policy["product"])
        self.assertEqual(self.grant.policy["product"]["account_scope"], "full")
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)
        self.assertNotIn(self.credential, json.dumps(self.grant.policy))

    async def test_403_uses_only_selected_credential_and_refuses_without_fallback(self):
        self.forbidden = True
        with self.assertRaises(ToolFailed) as caught:
            await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", {"path": "/projects/9876"}, ctx=self.call_context())
        self.assertNotIn(self.credential, str(caught.exception))
        self.assertEqual(len(self.calls), 1)

    async def test_exclusion_revocation_refuses_the_captured_grant_before_io(self):
        await asyncio.to_thread(
            set_policy, self.store, self.service.security, self.gitlab, True, False, ["gitlab_projects"],
        )
        with self.assertRaises((HTTPException, PermissionError)):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_projects", {}, ctx=self.call_context())
        self.assertEqual(self.calls, [])

    async def test_disabled_read_only_reconnect_and_actor_changes_refuse_before_io(self):
        await asyncio.to_thread(set_policy, self.store, self.service.security, self.gitlab, True, True)
        current, = await catalog_grants(self.service, "actor", self.gitlab)
        read_scope = replace(self.scope, grants=[current])
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(read_scope, current, "gitlab_api_write", {"method": "POST", "path": "/projects"}, ctx=self.call_context(scope=read_scope))
        with self.assertRaises((HTTPException, PermissionError)):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read", {"path": "/user"}, ctx=self.call_context())
        await asyncio.to_thread(set_policy, self.store, self.service.security, self.gitlab, False, False)
        with self.assertRaises(HTTPException):
            await self.service.resolve_grants("actor", [current.id])
        self.assertEqual(await catalog_grants(self.service, "actor", self.gitlab), [])
        await asyncio.to_thread(set_policy, self.store, self.service.security, self.gitlab, True, False)
        connect(self.store, self.service.security, self.gitlab, self.saved, "Reconnected")
        new_grant, = await catalog_grants(self.service, "actor", self.gitlab)
        self.assertNotEqual(new_grant.id, self.grant.id)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.service.credentials(self.scope, self.grant)
        with self.assertRaises(PermissionError):
            await self.service.credentials(replace(self.scope, actor_id="other", grants=[new_grant]), new_grant)
        self.assertEqual(self.calls, [])

    async def test_lost_ack_reuses_original_effect_and_reconciliation_never_replays(self):
        self.lose_ack = True
        args = {"method": "POST", "path": "/projects", "body": {"name": "Created once"}}
        with self.assertRaises(ToolFailed):
            await self.write(args)
        identity = effect_id(self.call_context(), ToolCallPart("unused", args, tool_call_id="call"))
        retry = await self.service.execution.tool(self.scope, self.grant, "gitlab_api_write", args, ctx=self.call_context())
        self.assertEqual(retry["retained_effect"], identity)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            evidence = load_evidence(self.database, row)
            self.assertEqual(evidence.phase, "dispatch_claimed")
            self.assertEqual(evidence.dispatch.path, "/projects")
            self.assertEqual(evidence.dispatch.method, "POST")
            self.assertEqual(evidence.observations[-1].outcome, "unknown")
            self.assertEqual(row.state, "pending")
            session = await db.get(Session, "session")
            session.active_turn, session.status = None, "idle"
            turn = await db.get(Turn, "turn")
            turn.status = "completed"
        observation = await reconcile_effect(self.database, self.service, self.user, identity)
        self.assertEqual(observation.effect_id, identity)
        self.assertEqual(observation.observation.outcome, "unknown")
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)
        self.assertIn(9876, self.projects)

    async def test_patch_and_delete_retain_actual_method_and_query(self):
        for index, (method, path, body) in enumerate((
            ("PATCH", "/user/preferences", {"theme_id": 3}),
            ("DELETE", "/projects/9876", None),
        )):
            args = {"method": method, "path": path, "params": {"permanently_remove": False}}
            if body is not None:
                args["body"] = body
            call_id = f"call-{index}"
            await self.write(args, call_id=call_id)
            identity = effect_id(self.call_context(call_id), ToolCallPart("unused", args, tool_call_id=call_id))
            async with self.database.sessions() as db:
                evidence = load_evidence(self.database, await db.get(Effect, identity))
            self.assertEqual(evidence.dispatch.method, method)
            self.assertEqual(evidence.dispatch.params, args["params"])
            self.assertEqual(evidence.acknowledgement["status_code"], 202 if method == "DELETE" else 200)

    async def test_secret_variable_is_dispatched_but_not_retained_or_returned(self):
        secret_value = secrets.token_urlsafe(30)
        args = {"method": "POST", "path": "/projects/9876/variables",
                "body": {"key": "SYNTHETIC_VALUE", "value": secret_value},
                "params": {"filter": {"value": secret_value}}}
        result = await self.write(args)
        self.assertEqual(self.variable_value, secret_value)
        self.assertNotIn(secret_value, json.dumps(result))
        identity = effect_id(self.call_context(), ToolCallPart("unused", args, tool_call_id="call"))
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            evidence = load_evidence(self.database, row)
            self.assertNotIn(secret_value, self.database.security.unseal(row.arguments).decode())
            self.assertNotIn(secret_value, evidence.model_dump_json())
            self.assertEqual(evidence.dispatch.payload["value"], "[redacted]")
            self.assertEqual(evidence.dispatch.params["filter"]["value"], "[redacted]")
            self.assertEqual(row.state, "confirmed")
            session = await db.get(Session, "session")
            session.active_turn, session.status = None, "idle"
            turn = await db.get(Turn, "turn")
            turn.status = "completed"
        receipt = await reconcile_effect(self.database, self.service, self.user, identity)
        self.assertEqual(receipt.observation.outcome, "confirmed")
        self.assertEqual(len(self.calls), 1)

    async def test_requester_role_change_after_reservation_blocks_dispatch(self):
        args = {"method": "POST", "path": "/projects", "body": {"name": "Refused"}}
        name = f"gitlab_{self.grant.id[:8]}_api_write"
        call = ToolCallPart(name, args, tool_call_id="call")
        definition = ToolDefinition(name=name, metadata={"taskonaut_connection": {
            "operation": "gitlab_api_write", "grant_id": self.grant.id,
        }})
        await EffectReceipts(self.database).before_tool_execute(
            self.call_context(), call=call, tool_def=definition, args=args,
        )
        async with self.database.sessions.begin() as db:
            user = await db.get(User, self.user.id)
            user.role = "member"
        with self.assertRaisesRegex(PermissionError, "role authority changed"):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_api_write", args, ctx=self.call_context())
        self.assertEqual(self.calls, [])

    async def test_goal_acceptance_pins_project_within_account_without_new_grant(self):
        policy = GitAcceptancePolicy(grant_id=self.grant.id, project_id="9876", ref="main", pipeline_source="push")
        terms = EngineeringGoalTerms(version=1, allowed_targets=(f"grant:{self.grant.id}",),
            allowed_effects=("read", "write"), deadline=None, acceptance_phase="source", acceptance_policy=policy)
        Goals.bind_targets(terms, "session", [self.grant])
        scope = replace(self.scope, goal_contract=GoalContractSnapshot(
            generation=1, session_id="session", objective="Create a project", terms=terms))
        self.assertEqual(AcceptanceService.selected(scope), (policy, self.grant))
        with self.assertRaises(PermissionError):
            Goals.authorize_tool(scope, "gitlab_api_write", {"method": "POST", "path": "/projects"},
                                 [self.grant], grant_id=self.grant.id)
        terms = terms.model_copy(update={"allowed_effects": ("read", "write", "publish", "deploy", "delete")})
        broad = replace(scope, goal_contract=scope.goal_contract.model_copy(update={"terms": terms}))
        Goals.authorize_tool(broad, "gitlab_api_write", {"method": "POST", "path": "/projects"},
                             [self.grant], grant_id=self.grant.id)
