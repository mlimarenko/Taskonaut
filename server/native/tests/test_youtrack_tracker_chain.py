"""The tracker chain through the real host dispatch and retained binding."""

import hashlib
import json
import secrets
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.db import Store
from cryptography.fernet import Fernet
from native.tests.connection_instances import catalog_grants, connect, seed_instance
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    DeterministicNode,
    LiteralBinding,
    ReferenceBinding,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorEffect,
    ConnectorEvidence,
    ConnectorObservation,
    load_evidence,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.security import Security
from taskonaut.settings import Settings

INSTANCE = "20000000-0000-4000-8000-000000000001"
PROJECT = "0-1"
ISSUE = "9-9"
READABLE = "ABC-1"


def issue():
    return {"id": ISSUE, "idReadable": READABLE, "project": {"id": PROJECT},
            "summary": "Needle", "description": "Body", "updated": 10, "commentsCount": 0}


class TrackerChainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="youtrack-tracker-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.store = Store(self.directory)
        settings = Settings(
            _env_file=None, data_dir=self.directory,
            database_url=f"sqlite+aiosqlite:///{self.store.path}",
            product_mode="standalone", database_schema="",
        )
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
        identity = SimpleNamespace(schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock())
        product = SimpleNamespace(store_proxy=self.store, security=source_security,
                                  settings=source_settings, identity=identity)
        self.service = ProductConnections(product, self.database)
        self.database.product_connections = self.service
        self.credential = secrets.token_urlsafe(32)
        instance = seed_instance(self.store, "youtrack", INSTANCE, "Projects")
        connect(self.store, self.service.security, instance, {
            "base_url": "https://youtrack.example.test", "token": self.credential,
            "project_ids": [PROJECT], "write": True, "kind": "personal",
        }, "Connected YouTrack")
        self.grant, = await catalog_grants(self.service, "actor", instance)
        self.scope = RunScope("session", "turn", "actor", "test", grants=[self.grant])
        user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
        async with self.database.sessions.begin() as db:
            db.add(user)
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private",
                           status="running", active_turn="turn", workspace_scope=self.scope.workspace_key))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="test", status="running",
                        request_key="request", request_fingerprint="request", prompt="test", workflow_id="turn",
                        connections=json.dumps([self.grant.id])))

        self.calls = []
        self.comments = []
        self.created_posts = 0
        self.project_issues = [issue()]
        self.current_issue = issue()
        original = httpx.AsyncClient

        def respond(request):
            path = request.url.path.removeprefix("/api/")
            self.calls.append((request.method, path))
            self.assertEqual(request.headers["Authorization"], f"Bearer {self.credential}")
            if path == f"admin/projects/{PROJECT}/issues":
                skip = int(request.url.params.get("$skip", 0))
                return httpx.Response(200, json=self.project_issues[skip:skip + 100])
            if path == "issues" and request.method == "POST":
                payload = json.loads(request.content)
                self.created_posts += 1
                self.current_issue = {
                    **issue(), "summary": payload["summary"],
                    "description": payload.get("description", "Body"), "project": payload["project"],
                }
                return httpx.Response(200, json=self.current_issue)
            if path == f"issues/{ISSUE}" and request.method == "GET":
                return httpx.Response(200, json=self.current_issue)
            if path == f"issues/{ISSUE}/comments" and request.method == "POST":
                payload = json.loads(request.content)
                comment = {"id": f"c-{len(self.comments) + 1}", "text": payload["text"],
                           "created": 1, "updated": None, "deleted": False,
                           "author": {"id": "2-8", "name": "Writer"}}
                self.comments.append(comment)
                return httpx.Response(200, json=comment)
            if path.startswith(f"issues/{ISSUE}/comments/c-"):
                return httpx.Response(200, json=self.comments[-1])
            raise AssertionError(f"Unexpected synthetic YouTrack path {request.method} {path}")

        transport = httpx.MockTransport(respond)
        patcher = patch("app.youtrack_tools.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.admit()

    async def admit(self):
        fetch = DeterministicNode(
            id="fetch", label="Fetch", operation="youtrack_issue_find_or_create",
            grant_id=self.grant.id,
            inputs={"query": LiteralBinding(value="needle"), "summary": LiteralBinding(value="Needle")},
            outputs=("issue_id",), outcomes=("success",),
        )
        comment = DeterministicNode(
            id="comment", label="Comment", operation="youtrack_issue_comment",
            grant_id=self.grant.id,
            inputs={"issue_id": ReferenceBinding(node_id="fetch", field="issue_id"),
                    "text": LiteralBinding(value="Plan ready")},
            outputs=("comment",), outcomes=("success",),
        )
        definition = AgentGraphDefinition(
            id="test-graph", name="Test graph", entry_node_id="fetch", nodes=(fetch, comment),
            edges=(
                AgentEdge(id="fetch-end", source_node_id="fetch", on_outcome="success", target_node_id="comment"),
                AgentEdge(id="comment-end", source_node_id="comment", on_outcome="success", target_node_id=None),
            ),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("fixture")
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch",
                                   started_at=datetime.now(UTC).isoformat()))
        await self.rebind()

    async def rebind(self):
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)

    async def advance(self, visit, node_id="comment"):
        async with self.database.sessions.begin() as db:
            run = await db.get(AgentGraphRun, "turn")
            run.visit = visit
            run.node_id = node_id
            db.add(AgentGraphVisit(turn_id="turn", ordinal=visit, node_id=node_id,
                                   started_at=datetime.now(UTC).isoformat()))
        await self.rebind()

    async def rewind(self, visit, node_id="fetch"):
        async with self.database.sessions.begin() as db:
            run = await db.get(AgentGraphRun, "turn")
            run.visit = visit
            run.node_id = node_id
        await self.rebind()

    async def seed_prior_selections(self, count=60):
        name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_find_or_create")
        async with self.database.sessions.begin() as db:
            for index in range(count):
                turn_id = f"prior-{index}"
                db.add(Turn(id=turn_id, session_id="session", actor_id="actor", model="test",
                            status="completed", request_key=turn_id, request_fingerprint=turn_id,
                            prompt="prior", workflow_id=turn_id, connections="[]"))
                await db.flush()
                prior_scope = RunScope("session", turn_id, "actor", "test", grants=[self.grant])
                evidence = ConnectorEvidence(
                    binding=ConnectorBinding(
                        scope=prior_scope, operation="youtrack_issue_find_or_create",
                        grant_id=self.grant.id, run_id=f"{turn_id}:visit:1",
                        call_id="visit_1", input_id=turn_id,
                    ),
                    requester_auth_version=1, requester_role="admin", phase="confirmed",
                    observations=[ConnectorObservation(
                        outcome="confirmed", basis="current_state",
                        observed_at=datetime.now(UTC).isoformat(),
                    )],
                    host_result={"value": {"issue_id": f"9-{index}", "project": {"id": PROJECT},
                                           "instance_id": INSTANCE}},
                )
                db.add(Effect(
                    id=f"prior-{index}", session_id="session", turn_id=turn_id, actor_id="actor",
                    tool_name=name, arguments=self.database.security.seal("{}"),
                    fingerprint="prior", state="confirmed",
                    settled_at=datetime.now(UTC).isoformat(),
                    resolution=self.database.security.seal(evidence.model_dump_json()),
                ))

    def host(self, operation, args, visit):
        return HostInvocation(
            self.scope.root_run_id, f"visit_{visit}", "turn",
            scoped_operation_name("youtrack", self.grant.id, operation), args,
        )

    async def test_chain_selects_the_issue_and_comment_is_not_repeated(self):
        find_args = {"query": "needle", "summary": "Needle"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertEqual(binding["issue_id"], ISSUE)
        self.assertEqual(binding["source_ref"], f"https://youtrack.example.test/issue/{READABLE}")

        await self.advance(2)
        comment_args = {"issue_id": binding["issue_id"], "text": "Plan ready"}
        first = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        self.assertEqual(first["comment"]["text"], "Plan ready")
        posts = [call for call in self.calls if call == ("POST", f"issues/{ISSUE}/comments")]
        self.assertEqual(len(posts), 1)

        repeated = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        self.assertEqual(repeated["comment"]["id"], first["comment"]["id"])
        posts = [call for call in self.calls if call == ("POST", f"issues/{ISSUE}/comments")]
        self.assertEqual(len(posts), 1)

    async def test_reused_binding_stays_confirmed_against_a_late_refusal(self):
        find_args = {"query": "needle", "summary": "Needle"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertFalse(binding["created"])
        name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_find_or_create")
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
        evidence = load_evidence(self.database, row)
        self.assertEqual((row.state, evidence.phase), ("confirmed", "confirmed"))
        effect = ConnectorEffect(self.database, row.id, evidence.binding, row.tool_name, {},
                                 AsyncMock(), retained_fingerprint=row.fingerprint)
        await effect.observe("not_dispatched", "refused", None)
        async with self.database.sessions() as db:
            row = await db.get(Effect, row.id)
        evidence = load_evidence(self.database, row)
        self.assertEqual(evidence.phase, "confirmed")
        self.assertEqual(evidence.observations[-1].outcome, "confirmed")
        self.assertEqual(row.state, "confirmed")

    async def test_current_turn_receipt_survives_many_prior_selections(self):
        await self.seed_prior_selections(60)
        find_args = {"query": "needle", "summary": "Needle"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertEqual(binding["issue_id"], ISSUE)
        await self.advance(2)
        comment_args = {"issue_id": binding["issue_id"], "text": "Plan ready"}
        result = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        self.assertEqual(result["comment"]["text"], "Plan ready")

    async def test_created_receipt_survives_a_late_state_observation(self):
        self.project_issues = []
        find_args = {"query": "missing", "summary": "Created"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertTrue(binding["created"])
        self.assertEqual(self.created_posts, 1)
        name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_find_or_create")
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect).where(
                Effect.tool_name == name, Effect.turn_id == "turn",
            ))).one()
        evidence = load_evidence(self.database, row)
        effect = ConnectorEffect(self.database, row.id, evidence.binding, row.tool_name, {},
                                 AsyncMock(), retained_fingerprint=row.fingerprint)
        await effect.observe("unknown", "insufficient_evidence", None)
        await self.rewind(1)
        repeated = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertEqual(repeated["issue_id"], binding["issue_id"])
        self.assertEqual(self.created_posts, 1)

    async def test_unconfirmed_effect_never_returns_a_host_result(self):
        find_args = {"query": "needle", "summary": "Needle"}
        full_name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_find_or_create")
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_find_or_create", grant_id=self.grant.id,
            run_id=self.scope.root_run_id, call_id="visit_1", input_id="turn",
        )
        fingerprint = hashlib.sha256(
            f"{full_name}:{json.dumps(find_args, sort_keys=True)}".encode()
        ).hexdigest()
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin",
            phase="dispatch_claimed",
            observations=[ConnectorObservation(
                outcome="unknown", basis="insufficient_evidence",
                observed_at=datetime.now(UTC).isoformat(),
            )],
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=binding.effect_id(), session_id="session", turn_id="turn", actor_id="actor",
                tool_name=full_name, arguments=self.database.security.seal(
                    json.dumps(find_args, sort_keys=True)),
                fingerprint=fingerprint, state="confirmed",
                settled_at=datetime.now(UTC).isoformat(),
                resolution=self.database.security.seal(evidence.model_dump_json()),
            ))
        before = list(self.calls)
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
                host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
            )
        self.assertEqual(self.calls, before)

    async def test_unconfirmed_issue_id_sends_no_provider_request(self):
        find_args = {"query": "needle", "summary": "Needle"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        self.assertEqual(binding["issue_id"], ISSUE)
        await self.advance(2)
        before = list(self.calls)
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_comment",
                {"issue_id": "9-8", "text": "Wrong target"},
                host_invocation=self.host(
                    "youtrack_issue_comment", {"issue_id": "9-8", "text": "Wrong target"}, 2,
                ),
            )
        self.assertEqual(self.calls, before)

    async def confirmed_comment(self):
        find_args = {"query": "needle", "summary": "Needle"}
        binding = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_find_or_create", find_args,
            host_invocation=self.host("youtrack_issue_find_or_create", find_args, 1),
        )
        await self.advance(2)
        comment_args = {"issue_id": binding["issue_id"], "text": "Plan ready"}
        first = await self.service.execution.tool(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        return comment_args, first

    async def retained_comment(self):
        name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_comment")
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
            return row.id, load_evidence(self.database, row)

    async def replace_comment_evidence(self, effect_id, evidence):
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.resolution = self.database.security.seal(evidence.model_dump_json())

    async def seed_fetch_output(self):
        from taskonaut.agent_graph_contracts import NodeResult, content_digest

        result = NodeResult(outcome="success", summary="Executed youtrack_issue_find_or_create",
                            data={"issue_id": ISSUE})
        async with self.database.sessions.begin() as db:
            visit = (await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == "turn", AgentGraphVisit.ordinal == 1,
            ))).one()
            visit.output = self.database.security.seal(result.model_dump_json())
            visit.output_digest = content_digest(result)

    async def test_confirmed_comment_result_is_recovered_without_provider_io(self):
        _comment_args, first = await self.confirmed_comment()
        effect_id, evidence = await self.retained_comment()
        self.assertEqual(evidence.phase, "dispatch_claimed")
        evidence.host_result = None
        await self.replace_comment_evidence(effect_id, evidence)
        await self.seed_fetch_output()
        before = list(self.calls)
        with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
              patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector"))),
              patch("app.youtrack_tools.httpx.AsyncClient", side_effect=AssertionError("provider")),
              patch("taskonaut.runtime.current",
                    return_value=SimpleNamespace(product_connections=self.service))):
            recovered = await self.database.graphs.recover_deterministic(self.scope, "turn")
        self.assertEqual(recovered.outcome, "success")
        self.assertEqual(recovered.data, first)
        self.assertEqual(self.calls, before)
        effect_id, evidence = await self.retained_comment()
        self.assertEqual(evidence.host_result, {"value": first})

    async def test_recovery_refuses_a_tampered_comment_receipt_without_provider_io(self):
        comment_args, first = await self.confirmed_comment()
        effect_id, clean = await self.retained_comment()

        def tampered(change):
            evidence = clean.model_copy(deep=True)
            evidence.host_result = None
            change(evidence)
            return evidence

        def reused_without_dispatch(evidence):
            evidence.phase = "confirmed"
            evidence.dispatch = None

        for evidence in (
            tampered(lambda value: setattr(value.dispatch, "path", "issues/9-8/comments")),
            tampered(lambda value: value.dispatch.before.update({"id": "9-8"})),
            tampered(lambda value: value.dispatch.before.update({"idReadable": "ABC-2"})),
            tampered(lambda value: value.dispatch.before["project"].update({"id": "0-99"})),
            tampered(lambda value: value.acknowledgement.update({"id": "c-999"})),
            tampered(lambda value: value.readbacks[-1].update({"text": "Another text"})),
            tampered(reused_without_dispatch),
        ):
            await self.replace_comment_evidence(effect_id, evidence)
            before = list(self.calls)
            with (patch.object(self.service, "credentials", new=AsyncMock(side_effect=AssertionError("credentials"))),
                  patch.object(self.service.connectors, "call", new=AsyncMock(side_effect=AssertionError("connector"))),
                  self.assertRaises(ToolFailed)):
                await self.service.execution.recover_host_result(
                    self.scope, self.grant, "youtrack_issue_comment", comment_args,
                    host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
                )
            self.assertEqual(self.calls, before)

        clean.host_result = None
        await self.replace_comment_evidence(effect_id, clean)
        recovered = await self.service.execution.recover_host_result(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        self.assertEqual(recovered, first)

    async def test_recovery_redacts_gateway_and_connector_secrets(self):
        from pydantic import SecretStr

        comment_args, _first = await self.confirmed_comment()
        effect_id, evidence = await self.retained_comment()
        gateway = secrets.token_urlsafe(24)
        self.database.settings.gateway_key = SecretStr(gateway)
        evidence.host_result = None
        evidence.readbacks[-1]["author"] = {
            "id": "2-8", "name": f"{self.credential} {gateway} Writer",
        }
        await self.replace_comment_evidence(effect_id, evidence)
        before = list(self.calls)
        with patch("app.youtrack_tools.httpx.AsyncClient", side_effect=AssertionError("provider")):
            recovered = await self.service.execution.recover_host_result(
                self.scope, self.grant, "youtrack_issue_comment", comment_args,
                host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
            )
        self.assertEqual(recovered["comment"]["author"]["name"], "[redacted] [redacted] Writer")
        self.assertNotIn(self.credential, json.dumps(recovered))
        self.assertNotIn(gateway, json.dumps(recovered))
        self.assertEqual(self.calls, before)
        effect_id, evidence = await self.retained_comment()
        self.assertNotIn(self.credential, json.dumps(evidence.host_result))
        self.assertNotIn(gateway, json.dumps(evidence.host_result))

    async def test_oversized_recovered_result_is_not_retained(self):
        comment_args, _first = await self.confirmed_comment()
        effect_id, evidence = await self.retained_comment()
        evidence.host_result = None
        evidence.readbacks[-1]["created"] = "x" * (256 * 1024 + 1)
        await self.replace_comment_evidence(effect_id, evidence)
        before = list(self.calls)
        with (patch("app.youtrack_tools.httpx.AsyncClient", side_effect=AssertionError("provider")),
              self.assertRaises(ToolFailed)):
            await self.service.execution.recover_host_result(
                self.scope, self.grant, "youtrack_issue_comment", comment_args,
                host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
            )
        self.assertEqual(self.calls, before)
        effect_id, evidence = await self.retained_comment()
        self.assertIsNone(evidence.host_result)

    async def retained_output_scope(self, units=1):
        """One admitted, retained root authority with the comment visit's own reservation."""
        from taskonaut.agent_graph_contracts import GraphAuthorityPolicy
        from taskonaut.agent_graph_models import AgentGraphAuthority, AgentGraphReservation

        run_id = self.scope.graph.run_id
        authority_id = self.database.graphs.root_authority_identity(run_id)
        async with self.database.sessions.begin() as db:
            scope = replace(self.scope, authority_id=authority_id)
            db.add(AgentGraphAuthority(
                id=authority_id, root_turn_id=run_id, parent_id=None, child_key="root",
                scope_digest=await self.database.graphs._authority_scope_digest(db, scope),
                manifest_digest=scope.graph.manifest_digest,
                policy=GraphAuthorityPolicy(
                    models=(), tools=("youtrack_issue_comment",), grants=(self.grant.id,),
                    capability_pins=self.database.graphs.capability_pins(("youtrack_issue_comment",)),
                    deadline=datetime.now(UTC) + timedelta(minutes=5), visits=8, transitions=8,
                    model_steps=0, inference_requests=0, tool_calls=8, output_bytes=262144,
                ).model_dump_json(),
            ))
            identity = f"{run_id}:visit:2:output"
            db.add(AgentGraphReservation(
                id="output-reservation", turn_id=run_id, visit=2, kind="output",
                identity=hashlib.sha256(identity.encode()).hexdigest(),
                authority_id=authority_id, reserved_units=units,
            ))
        return scope

    async def restore_output_units(self, units):
        from taskonaut.agent_graph_models import AgentGraphReservation

        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphReservation, "output-reservation")
            row.reserved_units = units

    async def test_recovered_result_is_refused_beyond_the_output_reservation(self):
        from taskonaut.agent_graph_service import GraphBudgetExceeded

        comment_args, first = await self.confirmed_comment()
        scope = await self.retained_output_scope(units=1)
        with self.assertRaises(GraphBudgetExceeded):
            await self.service.execution._check_reserved_output(
                scope, self.host("youtrack_issue_comment", comment_args, 2), first,
            )

    async def test_two_non_current_root_ordinals_each_check_their_own_reservation(self):
        from taskonaut.agent_graph_models import AgentGraphReservation

        # Both concurrent visits run while the serial cursor sits at visit 3.
        comment_args, first = await self.confirmed_comment()
        scope = await self.retained_output_scope()
        await self.advance(3, "fetch")
        self.assertEqual(scope.graph.visit, 2)
        async with self.database.sessions() as db:
            cursor, _ = await self.database.graphs.binding(db, "turn")
            _admission, definition, _routes = await self.database.graphs.definition_for(db, "turn")
            held = len(self.database.graphs.deterministic_result(
                definition.node("comment"), first,
            ).model_dump_json().encode())
        self.assertEqual(cursor.visit, 3)
        await self.restore_output_units(held)
        await self.service.execution._check_reserved_output(
            scope, self.host("youtrack_issue_comment", comment_args, 2), first,
        )

        # The visit-1 binding checks its own ordinal, never the visit-2 reservation.
        async with self.database.sessions() as db:
            admission, definition, _ = await self.database.graphs.definition_for(db, "turn")
            fetch_binding = self.database.graphs.pin(admission, definition.node("fetch"), 1)
        fetch_scope = replace(scope, graph=fetch_binding)
        fetch_args = {"query": "needle", "summary": "Needle"}
        fetch_host = self.host("youtrack_issue_find_or_create", fetch_args, 1)
        fetched = {"issue_id": "TEST-1"}
        with self.assertRaisesRegex(PermissionError, "retained output reservation"):
            await self.service.execution._check_reserved_output(fetch_scope, fetch_host, fetched)
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphReservation(
                id="fetch-output-reservation", turn_id="turn", visit=1, kind="output",
                identity=hashlib.sha256(b"turn:visit:1:output").hexdigest(),
                authority_id=scope.authority_id, reserved_units=1024,
            ))
        await self.service.execution._check_reserved_output(fetch_scope, fetch_host, fetched)
        # A cross-visit binding never borrows the sibling visit's reservation.
        cross_visit = replace(scope, graph=scope.graph.model_copy(update={"visit": 1}))
        with self.assertRaisesRegex(PermissionError, "immutable graph visit"):
            await self.service.execution._check_reserved_output(
                cross_visit, self.host("youtrack_issue_comment", comment_args, 2), first,
            )
        # Another authority cannot read this visit's reservation.
        with self.assertRaisesRegex(PermissionError, "retained output reservation"):
            await self.service.execution._check_reserved_output(
                replace(scope, authority_id="foreign-authority"),
                self.host("youtrack_issue_comment", comment_args, 2), first,
            )

    async def test_recovery_drops_nested_author_values(self):
        comment_args, _first = await self.confirmed_comment()
        effect_id, evidence = await self.retained_comment()
        evidence.host_result = None
        evidence.readbacks[-1]["author"] = {"id": "2-8", "name": {"nested": "value"}}
        await self.replace_comment_evidence(effect_id, evidence)
        before = list(self.calls)
        recovered = await self.service.execution.recover_host_result(
            self.scope, self.grant, "youtrack_issue_comment", comment_args,
            host_invocation=self.host("youtrack_issue_comment", comment_args, 2),
        )
        self.assertEqual(recovered["comment"]["author"], {"id": "2-8"})
        self.assertNotIn("nested", json.dumps(recovered))
        self.assertEqual(self.calls, before)

    async def test_comment_author_passes_the_strict_graph_boundary(self):
        from app.youtrack_tools import comment_result, safe_projection, scoped_comment

        body = json.dumps({"id": "c-1", "text": "Plan ready", "created": 1, "updated": None,
                           "deleted": False, "author": {"id": "2-8", "name": "Writer"}}).encode()
        comment = scoped_comment(safe_projection(body, "connection-token"))
        self.assertIs(type(comment["author"]), dict)
        self.assertEqual(comment["author"], {"id": "2-8", "name": "Writer"})
        result = comment_result({"id": ISSUE, "idReadable": READABLE, "project": {"id": PROJECT}}, comment)
        node = DeterministicNode(id="comment", label="Comment", operation="youtrack_issue_comment",
                                 grant_id=self.grant.id, outputs=("comment",), outcomes=("success",))
        projected = self.database.graphs.deterministic_result(node, result)
        self.assertEqual(projected.data["comment"]["author"], {"id": "2-8", "name": "Writer"})
