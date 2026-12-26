"""The tracker chain through the real host dispatch and retained binding."""

import asyncio
import hashlib
import json
import secrets
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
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
    GraphParameter,
    InputBinding,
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


class TrackerFixture(unittest.IsolatedAsyncioTestCase):
    shared = False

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
            **({"account_scope": "full"} if self.shared else {"project_ids": [PROJECT]}),
            "write": True, "kind": "personal",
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
            if path == f"admin/projects/{PROJECT}/customFields":
                return httpx.Response(200, json=[])
            if path == "issues" and request.method == "POST":
                payload = json.loads(request.content)
                self.created_posts += 1
                self.current_issue = {
                    **issue(), "summary": payload["summary"],
                    "description": payload.get("description", "Body"), "project": payload["project"],
                }
                return httpx.Response(200, json=self.current_issue)
            if path in {f"issues/{ISSUE}", f"issues/{READABLE}"} and request.method == "GET":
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
        patcher = patch("app.integrations.youtrack.httpx.AsyncClient",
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
        await self.admit_chain(fetch, comment)

    async def admit_chain(self, fetch, action, *following):
        turn_id = self.scope.turn_id
        nodes = (fetch, action, *following)
        if self.shared:
            for node in nodes:
                node.inputs["project"] = InputBinding(key="project")
        definition = AgentGraphDefinition(
            id="test-graph", name="Test graph", entry_node_id="fetch", nodes=nodes,
            parameters=(GraphParameter(key="project", label="Project", type="string", required=True),)
            if self.shared else (),
            edges=tuple(AgentEdge(id=f"{node.id}-end", source_node_id=node.id, on_outcome="success",
                                  target_node_id=target.id if target else None)
                        for node, target in zip(nodes, (*nodes[1:], None))) + tuple(
                AgentEdge(id=f"{node.id}-error", source_node_id=node.id, on_outcome=node.error_outcome,
                          target_node_id=None) for node in nodes if node.error_outcome
            ),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, turn_id)
            turn.prompt = self.database.security.seal("fixture")
            if self.shared:
                from taskonaut.agent_graph_instance import LaunchInputs, record_inputs

                record_inputs(self.database, db, turn, LaunchInputs(parameters={"project": PROJECT}),
                              start_instance=turn_id == "turn")
            db.add(AgentGraphAdmission(
                turn_id=turn_id, root_turn_id=turn_id, graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id=turn_id, node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id=turn_id, ordinal=1, node_id="fetch",
                                   started_at=datetime.now(UTC).isoformat()))
        await self.rebind()

    async def rebind(self):
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, self.scope.turn_id)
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


class WorkFixture(TrackerFixture):
    settle = False
    claim_error = False

    async def admit(self, *, release_only=False):
        self.database.settings.installation_id = "qa-taskonaut"
        self.database.settings.youtrack_claim_grant = self.grant.id
        self.grant, = await catalog_grants(self.service, "actor", INSTANCE)
        self.scope = replace(self.scope, grants=[self.grant])
        fetch = DeterministicNode(
            id="fetch", label="Select", operation="youtrack_issue_find_or_create", grant_id=self.grant.id,
            inputs={"issue_id": LiteralBinding(value=READABLE),
                    "summary": LiteralBinding(value="Needle")},
            outputs=("issue_id",), outcomes=("success",),
        )
        claim = DeterministicNode(
            id="claim", label="Claim", operation="youtrack_issue_claim", grant_id=self.grant.id,
            inputs={"issue_id": ReferenceBinding(node_id="fetch", field="issue_id")},
            outputs=("state", "comment_id"), outcomes=("success", "failure") if self.claim_error else ("success",),
            error_outcome="failure" if self.claim_error else None,
        )
        await self.admit_chain(
            fetch, *([] if release_only else [claim]),
            DeterministicNode(
                id="settle", label="Settle", operation="youtrack_issue_settle", grant_id=self.grant.id,
                inputs={"issue_id": ReferenceBinding(node_id="fetch", field="issue_id"),
                        "submission_id": LiteralBinding(value="submission")},
                outputs=("state", "comment_id"), outcomes=("success",),
            ) if self.settle else DeterministicNode(
                id="stop", label="Stop", operation="youtrack_issue_stop", grant_id=self.grant.id,
                inputs={"issue_id": ReferenceBinding(node_id="fetch", field="issue_id")},
                outputs=("state", "comment_id"), outcomes=("success",),
            ),
        )

    async def select_issue(self):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        from taskonaut.storage import ObjectStore

        graphs = self.database.graphs
        result = await graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(result.data["issue_id"], ISSUE)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        await graphs.complete(self.scope, result, conversation, ObjectStore(self.database.settings, self.database.security))
        await self.rebind()
        self.assertEqual(self.scope.graph.node_id, "claim")


class ClaimRefusalTests(WorkFixture):
    claim_error = True

    async def _provider_failure(self, *, post_dispatch, status=None, expected=None, record_evidence=True):
        from agent_workspace.youtrack.transport import TrackerError

        writes = []
        path = f"/api/issues/{ISSUE}"

        def request(method, url, params, body):
            if method != "GET":
                writes.append((method, url))
                raise TrackerError("private-provider-error", http_status=status)
            if url == "/api/issues" or url == path + "/comments":
                return []
            if url == path:
                if not post_dispatch:
                    raise TrackerError("private-provider-error", http_status=status)
                fields = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
                return {**issue(), "created": 1, "customFields": [
                    {"name": name, "value": value} for name, value in fields.items()
                ]}
            raise AssertionError(url)

        record = ConnectorEffect.record_error if record_evidence else AsyncMock()
        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
              patch.object(ConnectorEffect, "record_error", record),
              patch("agent_workspace.youtrack.transport.http_transport", return_value=request)):
            await self.select_issue()
            result = await self.database.graphs.execute_deterministic(self.scope, "turn")
            self.assertEqual(result.data, expected or {})
            self.assertNotIn("private-provider-error", result.model_dump_json())
            with self.assertRaises((ToolFailed, PermissionError)):
                await self.database.graphs.recover_deterministic(self.scope, "turn")
        self.assertEqual(len(writes), int(post_dispatch))

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_transport_failure_before_dispatch_has_no_reason(self):
        await self._provider_failure(post_dispatch=False)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failure_after_dispatch_has_no_reason_or_replay(self):
        await self._provider_failure(post_dispatch=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_forbidden_claim_read_reports_only_the_proven_status(self):
        await self._provider_failure(
            post_dispatch=False, status=403, expected={"failure_reason": "provider_access_denied", "failure_status": 403},
        )

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_unauthorized_claim_post_does_not_prove_non_dispatch(self):
        await self._provider_failure(post_dispatch=True, status=401)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_forbidden_read_without_a_durable_refusal_has_no_reason(self):
        await self._provider_failure(post_dispatch=False, status=403, record_evidence=False)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_race_refuses_before_write_and_does_not_replay(self):
        await self._race_refusal(record_evidence=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_pending_refusal_without_durable_evidence_has_no_reason(self):
        await self._race_refusal(record_evidence=False)

    async def _race_refusal(self, *, record_evidence):
        reads = 0
        writes = []
        path = f"/api/issues/{ISSUE}"

        def request(method, url, params, body):
            nonlocal reads
            if method != "GET":
                writes.append((method, url))
                raise AssertionError("Unexpected write")
            if url == "/api/issues":
                return []
            if url == path:
                reads += 1
                state = "Open" if reads == 1 else "In Progress"
                fields = {"State": {"name": state}, "Agent": "private-holder",
                          "Agent Host": "private-host", "Agent Session": "private-session"}
                return {**issue(), "created": 1, "customFields": [
                    {"name": name, "value": value} for name, value in fields.items()
                ]}
            raise AssertionError(url)

        record = ConnectorEffect.record_error if record_evidence else AsyncMock()
        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
              patch.object(ConnectorEffect, "record_error", record),
              patch("agent_workspace.youtrack.transport.http_transport", return_value=request)):
            await self.select_issue()
            result = await self.database.graphs.execute_deterministic(self.scope, "turn")
            self.assertEqual(result.data, {"failure_reason": "claim_refused"} if record_evidence else {})
            self.assertNotIn("private-", result.model_dump_json())
            with self.assertRaises((ToolFailed, PermissionError)):
                await self.database.graphs.recover_deterministic(self.scope, "turn")
        self.assertEqual(writes, [])
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect).where(Effect.tool_name.contains("issue_claim")))).one()
            if record_evidence:
                self.assertEqual(row.state, "not_dispatched")
                self.assertEqual(load_evidence(self.database, row).observations[-1].basis, "refused")
            else:
                self.assertNotEqual(row.state, "not_dispatched")


class TrackerClaimTests(WorkFixture):
    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_claim_turns_have_distinct_journal_entries(self):
        from agent_workspace.youtrack.claim import claimant

        from taskonaut.integrations.youtrack_claim import run_work_operation

        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        comments = []
        deletes = []
        path = f"/api/issues/{ISSUE}"

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url.startswith(path + "/comments/"):
                    return next(row for row in comments if url.endswith("/" + row["id"]))
                self.assertEqual(url, path)
                return {**issue(), "created": 1, "customFields": [
                    {"name": name, "value": value} for name, value in state.items()
                ]}
            if method == "DELETE":
                deletes.append(url)
                return None
            if url == path + "/comments":
                row = {"id": f"7-{len(comments) + 1}", "created": 100000 * (len(comments) + 1),
                       "text": body["text"], "author": {"id": "2-1"}, "updated": None, "deleted": False}
                comments.append(row)
                return row
            if url == "/api/commands":
                state["State"] = {"name": "In Progress"}
                return None
            self.assertEqual(url, path)
            state.update({item["name"]: item["value"] for item in body["customFields"]})
            return None

        credentials = {"base_url": "https://youtrack.example.test", "token": self.credential,
                       "project_ids": [PROJECT], "write": True}
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        results = []
        with patch("agent_workspace.youtrack.transport.http_transport", return_value=request):
            for turn in ("turn", "next"):
                effect = SimpleNamespace(
                    binding=SimpleNamespace(scope=replace(self.scope, turn_id=turn),
                                            operation="youtrack_issue_claim"),
                    database=self.database, loop=asyncio.get_running_loop(),
                    authorize=AsyncMock(), claim=AsyncMock(), prepare=AsyncMock(),
                    acknowledge=AsyncMock(), observe=AsyncMock(),
                )
                result = await run_work_operation(effect, target, credentials, shared_account=False)
                results.append(result)
                effect.acknowledge.assert_awaited_once_with({"comment_id": result["comment_id"]})
                effect.observe.assert_awaited_once_with("confirmed", "current_state", result)
                state["State"] = {"name": "Open"}
        self.assertEqual([result["claim_turn_id"] for result in results], ["turn", "next"])
        self.assertEqual([result["comment_id"] for result in results], ["7-1", "7-2"])
        self.assertEqual([claimant(row["text"]) for row in comments], ["session", "session"])
        self.assertIn("Ход: `turn`", comments[0]["text"])
        self.assertIn("Ход: `next`", comments[1]["text"])
        self.assertNotEqual(comments[0]["text"], comments[1]["text"])
        self.assertEqual(deletes, [])

    async def test_unenrolled_grant_cannot_claim(self):
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            await self.select_issue()
            self.database.settings.youtrack_claim_grant = ""
            with self.assertRaises((PermissionError, ToolFailed)):
                await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(self.calls, [("GET", f"issues/{READABLE}")])

    async def test_issue_selection_alone_does_not_authorize_release(self):
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            await self.select_issue()
            await self.advance(3, "stop")
            with self.assertRaises((PermissionError, ToolFailed)):
                await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(self.calls, [("GET", f"issues/{READABLE}")])

    def test_claim_enrollment_requires_installed_client(self):
        with patch("importlib.metadata.version", side_effect=ModuleNotFoundError), self.assertRaisesRegex(
            ValueError, "Install agent-workspace",
        ):
            Settings(_env_file=None, TASKONAUT_YOUTRACK_CLAIM_GRANT=self.grant.id)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_holder_change_before_stamp_preserves_the_claim_journal(self):
        await self.exercise_claim(conflict=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_reclaim_retires_only_own_prior_comment_and_recovers_without_writes(self):
        await self.exercise_claim(conflict=False)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_release_uses_confirmed_holder_and_recovers_without_writes(self):
        await self.exercise_claim(conflict=False, release="success")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_timeout_after_claim_readback_recovers_without_writes(self):
        await self.exercise_claim(conflict=False, release="timeout")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_owner_cannot_stop_generic_failed_claim(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="failed")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_owner_can_stop_stopped_claim_with_no_retained_output(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="stopped")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failed_claim_release_refuses_pending_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="failed",
                                  recovery_effect_state="pending")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_stopped_claim_release_refuses_pending_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="stopped",
                                  recovery_effect_state="pending")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failed_claim_release_refuses_failed_unknown_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="failed",
                                  recovery_effect_state="failed")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_stopped_claim_release_refuses_failed_unknown_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="stopped",
                                  recovery_effect_state="failed")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failed_claim_release_refuses_confirmed_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="failed",
                                  recovery_effect_state="confirmed")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_stopped_claim_release_allows_not_dispatched_write(self):
        await self.exercise_claim(conflict=False, release="failed_turn", prior_status="stopped",
                                  recovery_effect_state="not_dispatched")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_release_refuses_another_holder_even_with_same_session_id(self):
        await self.exercise_claim(conflict=False, release="changed")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_release_does_not_consume_a_later_claim_by_the_same_session(self):
        await self.exercise_claim(conflict=False, release="replaced")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_edited_claim_is_not_a_release_receipt(self):
        await self.exercise_claim(conflict=False, release="edited")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_deleted_losing_claim_does_not_block_the_holder(self):
        await self.exercise_claim(conflict=False, release="withdrawn")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_release_refuses_an_unconfirmed_claim_comment(self):
        await self.exercise_claim(conflict=False, release="tampered")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_lost_release_response_does_not_repeat_the_transition(self):
        await self.exercise_claim(conflict=False, release="lost")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_interrupted_stamp_recovers_only_the_missing_comment(self):
        await self.exercise_claim(conflict=False, release="stamp_lost")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_uncertain_stop_comment_is_never_resent(self):
        await self.exercise_claim(conflict=False, release="comment_lost")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_legacy_stop_evidence_without_progress_keeps_uncertainty(self):
        await self.exercise_claim(conflict=False, release="lost", tamper="legacy")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_intervening_comment_blocks_stop_recovery(self):
        await self.exercise_claim(conflict=False, release="lost", tamper="intervening")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_wrong_latest_state_blocks_stop_recovery(self):
        await self.exercise_claim(conflict=False, release="lost", tamper="state")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_tampered_stop_fence_blocks_recovery(self):
        await self.exercise_claim(conflict=False, release="lost", tamper="fence")

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_host_reconcile_never_writes_interrupted_stop_after_turn_failure(self):
        await self.exercise_claim(conflict=False, release="lost", reconcile=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_host_reconcile_keeps_legacy_stop_uncertain(self):
        await self.exercise_claim(conflict=False, release="lost", tamper="legacy", reconcile=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_confirmed_stop_recovers_without_retained_host_result(self):
        await self.exercise_claim(conflict=False, release="success", strip_stop_result=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_reconcile_preserves_confirmed_stop_without_host_result(self):
        await self.exercise_claim(conflict=False, release="success", strip_stop_result=True, reconcile=True)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_reconcile_racing_stop_confirmation_preserves_receipt(self):
        await self.exercise_claim(conflict=False, release="success", strip_stop_result=True, reconcile="race")

    async def exercise_claim(self, *, conflict, release=None, prior_status="failed", recovery_effect_state=None,
                             tamper=None, reconcile=False, strip_stop_result=False):
        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        comments = []
        activities = []
        writes = []
        updated = [10]
        path = f"/api/issues/{ISSUE}"

        def activity(kind, timestamp, **fields):
            row = {"id": f"9-{len(activities) + 1}", "timestamp": timestamp, **kind, **fields}
            activities.append(row)

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    return next(row for row in comments if url.endswith("/" + row["id"]))
                self.assertEqual(url, path)
                return {**issue(), "created": 1, "updated": updated[0], "customFields": [
                    {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                    for name, value in state.items()
                ]}
            writes.append((method, url))
            if url == path + "/comments":
                if body["text"].startswith("## Остановился"):
                    self.assertEqual(state["State"]["name"], "Open")
                    row = {"id": "7-3", "created": 22, "updated": None, "deleted": False, "text": body["text"]}
                    comments.append(row)
                    updated[0] = 22
                    activity({"$type": "CommentActivityItem", "category": {"id": "CommentsCategory"}},
                             22, added=[{"id": "7-3", "created": 22}], target={"id": "7-3"}, removed=[])
                    if release == "comment_lost":
                        from agent_workspace.youtrack.transport import TrackerError

                        raise TrackerError("simulated lost stop comment response")
                    return row
                fresh = {"id": "7-1", "created": 10, "text": body["text"], "author": {"id": "2-1"},
                         "updated": None, "deleted": False}
                if not conflict:
                    comments.extend([{**fresh, "id": "7-0", "created": 1}, {**fresh, "id": "7-2", "text": "Note"}])
                comments.append(fresh)
                activity({"$type": "CommentActivityItem", "category": {"id": "CommentsCategory"}},
                         10, added=[{"id": "7-1", "created": 10}], target={"id": "7-1"}, removed=[])
                return fresh
            if method == "DELETE":
                self.assertEqual(url, path + "/comments/7-0")
                comments.pop(0)
                return None
            if url == path:
                state.update({f["name"]: f["value"] for f in body["customFields"]})
                updated[0] = 12 if state["State"]["name"] == "In Progress" else 21
                if release == "stamp_lost" and state["State"]["name"] == "Open":
                    from agent_workspace.youtrack.transport import TrackerError

                    raise TrackerError("simulated lost stop stamp response")
                return None
            self.assertEqual(url, "/api/commands")
            if body["query"] == "State: Open":
                state["State"] = {"name": "Open"}
                updated[0] = 20
                activity({"$type": "CustomFieldActivityItem", "category": {"id": "CustomFieldCategory"},
                          "field": {"id": "State"}}, 20, added=[{"name": "Open"}],
                         removed=[{"name": "In Progress"}])
                if release == "lost":
                    raise TimeoutError
                return None
            state["State"] = {"name": "In Progress"}
            updated[0] = 11
            activity({"$type": "CustomFieldActivityItem", "category": {"id": "CustomFieldCategory"},
                      "field": {"id": "State"}}, 11, added=[{"name": "In Progress"}],
                     removed=[{"name": "Open"}])
            if conflict:
                state["Agent Session"] = "another-session"

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
        ):
            await self.select_issue()
            graphs = self.database.graphs
            expected = [("POST", path + "/comments"), ("POST", "/api/commands")]
            if conflict:
                with self.assertRaisesRegex(RuntimeError, "Operation failed"):
                    await graphs.execute_deterministic(self.scope, "turn")
                with self.assertRaisesRegex(ToolFailed, "will not be repeated"):
                    await graphs.recover_deterministic(self.scope, "turn")
            else:
                result = await graphs.execute_deterministic(self.scope, "turn")
                self.assertEqual(result.data["comment_id"], "7-1")
                self.assertEqual(state["Agent Session"], self.scope.session_id)
                if release in {"failed_turn", "timeout"}:
                    name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_claim")
                    async with self.database.sessions.begin() as db:
                        row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
                        evidence = load_evidence(self.database, row)
                        evidence.host_result = None
                        row.resolution = self.database.security.seal(evidence.model_dump_json())
                if release != "failed_turn":
                    recovered = await graphs.recover_deterministic(self.scope, "turn")
                    self.assertEqual(recovered.data, result.data)
                self.assertEqual([row["id"] for row in comments], ["7-2", "7-1"])
                expected.extend([("POST", path), ("DELETE", path + "/comments/7-0")])
            self.assertEqual(writes, expected)
            if release:
                from pydantic_ai import Conversation, ConversationTypeAdapter

                from taskonaut.storage import ObjectStore

                if release == "failed_turn":
                    async with self.database.sessions.begin() as db:
                        (await db.get(Session, "session")).active_turn = "next"
                        db.add(Turn(id="next", session_id="session", actor_id="actor", model="test",
                                    status="running", request_key="next", request_fingerprint="next",
                                    prompt="release", workflow_id="next", connections=json.dumps([self.grant.id])))
                    self.scope = replace(self.scope, turn_id="next", graph=None)
                    await self.admit(release_only=True)
                    lookup = self.service.execution._confirmed_tracker_issue
                    args = {"issue_id": ISSUE, **({"project": PROJECT} if self.shared else {})}
                    for unfinished in ("queued", "starting", "running", "saving", "waiting"):
                        async with self.database.sessions.begin() as db:
                            (await db.get(Turn, "turn")).status = unfinished
                        with self.assertRaises(PermissionError):
                            await lookup(self.scope, self.grant, args, action="youtrack_issue_stop")
                    async with self.database.sessions.begin() as db:
                        (await db.get(Turn, "turn")).status = prior_status
                        actor = await db.get(User, "actor")
                        if recovery_effect_state is not None:
                            unresolved = recovery_effect_state in {"pending", "failed"}
                            evidence = ConnectorEvidence(
                                binding=ConnectorBinding(
                                    scope=replace(self.scope, turn_id="turn", graph=None),
                                    operation="youtrack_issue_comment", grant_id=self.grant.id,
                                    run_id="other-write", call_id="other-write", input_id="turn",
                                ),
                                requester_auth_version=actor.auth_version, requester_role=actor.role,
                                phase="dispatch_claimed",
                                observations=[ConnectorObservation(
                                    outcome="unknown", basis="insufficient_evidence",
                                    observed_at=datetime.now(UTC).isoformat(),
                                )],
                            ) if unresolved else None
                            resolution = self.database.security.seal(evidence.model_dump_json()) if evidence else None
                            db.add(Effect(
                                id="other-write", session_id="session", turn_id="turn", actor_id="actor",
                                tool_name=scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_comment"),
                                arguments=self.database.security.seal("{}"), fingerprint="other-write",
                                state=recovery_effect_state, resolution=resolution,
                                settled_at=None if recovery_effect_state == "pending" else datetime.now(UTC).isoformat(),
                            ))
                    if recovery_effect_state in {"pending", "failed"}:
                        with self.assertRaisesRegex(PermissionError, "unresolved action"):
                            await lookup(self.scope, self.grant, args, action="youtrack_issue_stop")
                        async with self.database.sessions() as db:
                            row = await db.get(Effect, "other-write")
                            self.assertEqual((row.state, row.resolution), (recovery_effect_state, resolution))
                            self.assertEqual((await db.get(Turn, "turn")).status, prior_status)
                        self.assertEqual(writes, expected)
                        self.assertEqual(state["State"]["name"], "In Progress")
                        return
                    async with self.database.sessions.begin() as db:
                        actor = await db.get(User, "actor")
                        actor.auth_version += 1
                    with self.assertRaises(PermissionError):
                        await lookup(self.scope, self.grant, args, action="youtrack_issue_stop")
                    async with self.database.sessions.begin() as db:
                        actor = await db.get(User, "actor")
                        actor.auth_version -= 1
                    for invalid in (replace(self.scope, visibility="shared"), replace(self.scope, actor_id="other")):
                        with self.assertRaises(PermissionError):
                            await lookup(invalid, self.grant, args, action="youtrack_issue_stop")
                    with self.assertRaises(PermissionError):
                        await lookup(self.scope, self.grant, {**args, "issue_id": "9-8"}, action="youtrack_issue_stop")
                    result = await graphs.execute_deterministic(self.scope, "next")
                turn_id = self.scope.turn_id
                conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=turn_id)).decode()
                await graphs.complete(self.scope, result, conversation, ObjectStore(self.database.settings, self.database.security))
                await self.rebind()
                self.assertEqual(self.scope.graph.node_id, "stop")
                if release == "tampered":
                    name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_claim")
                    async with self.database.sessions.begin() as db:
                        row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
                        evidence = load_evidence(self.database, row)
                        evidence.acknowledgement = {"comment_id": "7-9"}
                        row.resolution = self.database.security.seal(evidence.model_dump_json())
                    with self.assertRaises((PermissionError, ToolFailed)):
                        await graphs.execute_deterministic(self.scope, "turn")
                    self.assertEqual(writes, expected)
                    return
                if release == "success":
                    lookup = self.service.execution._confirmed_tracker_issue
                    resealed = replace(self.grant, credential="different-envelope")
                    args = {"issue_id": ISSUE, **({"project": PROJECT} if self.shared else {})}
                    confirmed = await lookup(self.scope, resealed, args, action="youtrack_issue_stop")
                    self.assertEqual(confirmed["comment_id"], "7-1")
                    changed = replace(self.grant, revision=self.grant.revision + 1)
                    with self.assertRaises(PermissionError):
                        await lookup(self.scope, changed, args, action="youtrack_issue_stop")
                if release == "changed":
                    state["Agent Host"] = "foreign"
                if release == "replaced":
                    comments.append({**comments[-1], "id": "7-4", "created": 30})
                if release == "edited":
                    comments[-1]["updated"] = 20
                if release == "withdrawn":
                    other = comments[-1]["text"].replace(f"`{self.scope.session_id}`", "`other`")
                    comments.append({"id": "7-4", "text": other, "created": 15, "deleted": True})
                if release in {"success", "withdrawn", "timeout", "failed_turn"}:
                    if prior_status == "failed" and release == "failed_turn":
                        with self.assertRaises((PermissionError, ToolFailed)):
                            await graphs.execute_deterministic(self.scope, turn_id)
                        self.assertEqual(writes, expected)
                        self.assertEqual(state["State"]["name"], "In Progress")
                        return
                    stopped = await graphs.execute_deterministic(self.scope, turn_id)
                    self.assertEqual(stopped.data["comment_id"], "7-3")
                    self.assertEqual(stopped.data["state"], "Open")
                    self.assertEqual(stopped.summary, "YouTrack issue ABC-1: Open. "
                                     "The result was not accepted; the issue is open for further work.")
                    if strip_stop_result:
                        name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_stop")
                        async with self.database.sessions.begin() as db:
                            row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
                            evidence = load_evidence(self.database, row)
                            evidence.host_result = None
                            if reconcile == "race":
                                confirmation = evidence.observations.pop()
                                readback = evidence.readbacks.pop()
                                row.state = "failed"
                            row.resolution = self.database.security.seal(evidence.model_dump_json())
                            effect_id = row.id
                            if reconcile:
                                (await db.get(Session, "session")).active_turn = None
                                (await db.get(Turn, "turn")).status = "failed"
                                user = await db.get(User, "actor")
                        if reconcile:
                            from taskonaut.connector_effects import ConnectorEffect, reconcile_effect

                            original_observe = ConnectorEffect.observe

                            async def confirm_before_unknown(effect, outcome, basis, value, **kwargs):
                                await original_observe(effect, confirmation.outcome, confirmation.basis, readback)
                                await original_observe(effect, outcome, basis, value, **kwargs)

                            if reconcile == "race":
                                with patch.object(ConnectorEffect, "observe", confirm_before_unknown):
                                    observed = await reconcile_effect(self.database, self.service, user, effect_id)
                            else:
                                observed = await reconcile_effect(self.database, self.service, user, effect_id)
                            self.assertEqual(observed.observation.outcome, "confirmed")
                            async with self.database.sessions.begin() as db:
                                row = await db.get(Effect, effect_id)
                                evidence = load_evidence(self.database, row)
                                self.assertEqual(evidence.observations[-1].outcome, "confirmed")
                                self.assertIsNone(evidence.host_result)
                                (await db.get(Session, "session")).active_turn = "turn"
                                (await db.get(Turn, "turn")).status = "running"
                    self.assertEqual((await graphs.recover_deterministic(self.scope, turn_id)).data, stopped.data)
                    expected.extend([("POST", "/api/commands"), ("POST", path), ("POST", path + "/comments")])
                else:
                    with self.assertRaises(RuntimeError):
                        await graphs.execute_deterministic(self.scope, "turn")
                    if release in {"lost", "stamp_lost"}:
                        expected.append(("POST", "/api/commands"))
                        if release == "stamp_lost":
                            expected.append(("POST", path))
                        if tamper == "legacy":
                            name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_stop")
                            async with self.database.sessions.begin() as db:
                                row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
                                evidence = load_evidence(self.database, row)
                                evidence.progress = []
                                row.resolution = self.database.security.seal(evidence.model_dump_json())
                        if tamper == "intervening":
                            comments.append({"id": "7-9", "text": "Intervening", "created": 23,
                                             "updated": None, "deleted": False})
                        if tamper == "state":
                            state["Agent Session"] = "another-session"
                        if tamper == "fence":
                            from taskonaut.target_claim_models import TargetClaim

                            async with self.database.sessions.begin() as db:
                                row = (await db.scalars(select(TargetClaim).where(
                                    TargetClaim.target.like(f"grant:{self.grant.id}:youtrack-claim:%"),
                                ))).one()
                                row.digests = "[]"
                        if reconcile:
                            from taskonaut.connector_effects import reconcile_effect

                            async with self.database.sessions.begin() as db:
                                await db.get(Session, "session")
                                (await db.get(Session, "session")).active_turn = None
                                (await db.get(Turn, "turn")).status = "failed"
                                user = await db.get(User, "actor")
                                name = scoped_operation_name(
                                    "youtrack", self.grant.id, "youtrack_issue_stop",
                                )
                                effect_row = (await db.scalars(select(Effect).where(
                                    Effect.tool_name == name,
                                ))).one()
                                effect_row.state = "failed"
                                effect_id = effect_row.id
                            observed = await reconcile_effect(self.database, self.service, user, effect_id)
                            self.assertEqual(observed.observation.outcome, "unknown")
                            async with self.database.sessions() as db:
                                row = await db.get(Effect, effect_id)
                                self.assertNotEqual(row.state, "confirmed")
                        elif tamper is not None:
                            with self.assertRaises((ToolFailed, PermissionError)):
                                await graphs.recover_deterministic(self.scope, "turn")
                        else:
                            recovered = await graphs.recover_deterministic(self.scope, "turn")
                            self.assertEqual(recovered.data, {
                                "issue_id": ISSUE, "id_readable": READABLE, "project": {"id": PROJECT},
                                "state": "Open", "session_id": self.scope.session_id, "comment_id": "7-3",
                            })
                            expected.append(("POST", path + "/comments"))
                            if release == "lost":
                                name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_stop")
                                async with self.database.sessions.begin() as db:
                                    row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
                                    evidence = load_evidence(self.database, row)
                                    self.assertEqual([step.name for step in evidence.progress],
                                                     ["transition", "comment"])
                                    evidence.host_result = None
                                    evidence.observations = []
                                    evidence.readbacks = []
                                    evidence.acknowledgement = None
                                    row.resolution = self.database.security.seal(evidence.model_dump_json())
                                    row.state = "failed"
                                again = await graphs.recover_deterministic(self.scope, "turn")
                                self.assertEqual(again.data, recovered.data)
                    elif release == "comment_lost":
                        expected.extend([
                            ("POST", "/api/commands"), ("POST", path), ("POST", path + "/comments"),
                        ])
                        with self.assertRaises((ToolFailed, PermissionError)):
                            await graphs.recover_deterministic(self.scope, "turn")
                self.assertEqual(writes, expected)


class SharedTrackerTests(TrackerClaimTests):
    shared = True

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_session_holding_another_project_cannot_claim_again(self):
        searches = []

        def request(method, url, params, body):
            self.assertEqual(method, "GET")
            if url == "/api/issues":
                searches.append(params["query"])
                return [{"idReadable": "OTHER-1"}]
            self.assertEqual(url, f"/api/issues/{ISSUE}")
            return {**issue(), "customFields": [
                {"name": name, "value": {"name": "Open"} if name == "State" else None}
                for name in ("State", "Agent", "Agent Host", "Agent Session")
            ]}

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
        ):
            await self.select_issue()
            with self.assertRaisesRegex(RuntimeError, "Operation failed"):
                await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(len(searches), 1)
        self.assertIn(self.scope.session_id, searches[0])
        self.assertNotIn("project:", searches[0])

    async def test_project_must_match_launch_before_provider_read(self):
        for project in (None, "0-2"):
            args = {"issue_id": ISSUE, "summary": "Needle"}
            if project:
                args["project"] = project
            operation = "youtrack_issue_find_or_create"
            with self.assertRaises(PermissionError):
                await self.service.execution.tool(
                    self.scope, self.grant, operation, args, host_invocation=self.host(operation, args, 1),
                )
        self.assertEqual(self.calls, [])

    async def test_selected_issue_must_belong_to_the_pinned_project(self):
        self.current_issue["project"] = {"id": "0-2"}
        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            self.assertRaisesRegex(RuntimeError, "Operation failed"),
        ):
            await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(self.calls, [("GET", f"issues/{READABLE}")])

    async def test_claim_cannot_reuse_selection_for_another_project(self):
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            await self.select_issue()
            with self.assertRaises(PermissionError):
                await self.service.execution._confirmed_tracker_issue(
                    self.scope, self.grant, {"issue_id": ISSUE, "project": "0-2"}, action="youtrack_issue_claim",
                )
        self.assertEqual(self.calls, [("GET", f"issues/{READABLE}")])


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class TrackerSettlementTests(WorkFixture):
    settle = True
    shared = True

    async def test_verified_delivery_reaches_done(self):
        await self.exercise_settlement(accepted=True)

    async def test_direct_delivery_stays_in_review_for_live_verification(self):
        await self.exercise_settlement(accepted=True, review_only=True)

    async def test_review_receipt_rejects_an_edited_original_claim(self):
        await self.exercise_settlement(accepted=True, review_only=True, edited="claim")

    async def test_review_receipt_rejects_an_edited_submission(self):
        await self.exercise_settlement(accepted=True, review_only=True, edited="submission")

    def test_review_policy_is_explicit_and_rejects_unsupported_paths(self):
        from pydantic import ValidationError

        from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy

        base = {"grant_id": "git", "project_id": "1", "target_branch": "main"}
        normal = DeliveryAcceptancePolicy(**base)
        self.assertNotIn("tracker_completion_stage", normal.model_dump(mode="json"))
        opted = DeliveryAcceptancePolicy(**base, tracker_completion_stage="review")
        self.assertEqual(opted.model_dump(mode="json")["tracker_completion_stage"], "review")
        for extra in (
            {"tracker_completion_stage": "done"},
            {"tracker_completion_stage": "review", "pipeline_source": "push"},
            {"tracker_completion_stage": "review", "stand": {"grant_id": "api", "result_sha256": "a" * 64}},
            {"tracker_completion_stage": "review", "external_decision": {
                "approvers": [{"user_id": 1, "username": "reviewer"}],
            }},
        ):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                DeliveryAcceptancePolicy(**base, **extra)

    async def test_rejected_delivery_returns_to_open(self):
        await self.exercise_settlement(accepted=False)

    async def test_unrelated_delivery_does_not_submit(self):
        await self.exercise_settlement(accepted=True, root="another")

    async def test_lost_done_response_is_not_replayed(self):
        await self.exercise_settlement(accepted=True, lost=True)

    async def test_unacknowledged_review_command_reserves_the_claim_across_turns(self):
        await self.exercise_settlement(accepted=True, uncertain=True)

    async def test_edited_submission_prevents_done(self):
        await self.exercise_settlement(accepted=True, edited="submission")

    async def test_claim_edited_during_review_prevents_done(self):
        await self.exercise_settlement(accepted=True, edited="claim")

    async def exercise_settlement(self, *, accepted, root="turn", lost=False, uncertain=False, edited=False,
                                  review_only=False):
        from pydantic_ai import Conversation, ConversationTypeAdapter

        from taskonaut.integrations.youtrack_delivery import DeliveryDecision
        from taskonaut.storage import ObjectStore

        decision = DeliveryDecision(
            root_turn_id=root if review_only else "delivery", claim_turn_id=root, issue_id=ISSUE, claim_comment_id="7-10",
            reviewer_session_id="reviewer", accepted=accepted,
            project_id=1, iid=5, sha="a" * 40, mr_url="https://git.example.test/a/b/-/merge_requests/5",
            pipeline_url="https://git.example.test/a/b/-/pipelines/8",
            direct_goal=review_only, tracker_completion_stage="review" if review_only else None,
        )
        path = f"/api/issues/{ISSUE}"
        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        comments, activities, transitions = [], [], []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    return next(row for row in comments if url.endswith("/" + row["id"]))
                self.assertEqual(url, path)
                return {**issue(), "created": 1, "customFields": [
                    {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                    for name, value in state.items()
                ]}
            self.assertEqual(method, "POST")
            timestamp = 10 + len(activities)
            event = {"id": f"9-{timestamp}", "timestamp": timestamp}
            if url == path + "/comments":
                row = {"id": f"7-{timestamp}", "created": timestamp, "updated": None,
                       "deleted": False, "text": body["text"]}
                comments.append(row)
                if edited == "claim" and len(comments) == (2 if review_only else 3):
                    comments[0]["updated"] = timestamp
                if edited == "submission" and len(comments) == (2 if review_only else 3):
                    comments[1]["text"] = "Changed after verification"
                activities.append({**event, "$type": "CommentActivityItem", "added": [row],
                                   "target": {"id": row["id"]}, "removed": []})
                return row
            if url == path:
                state.update({f["name"]: f["value"] for f in body["customFields"]})
                return None
            self.assertEqual(url, "/api/commands")
            self.assertEqual(body["issues"], [{"id": ISSUE}])
            destination = body["query"].removeprefix("State: ")
            transitions.append(destination)
            if uncertain and destination == "Review":
                raise TimeoutError
            state["State"] = {"name": destination}
            activities.append({**event, "field": {"id": "State"}, "added": [state["State"]]})
            if lost and destination == "Done":
                raise TimeoutError
            return None

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
            patch("taskonaut.integrations.youtrack_delivery.delivery_decision", return_value=decision),
        ):
            await self.select_issue()
            graphs = self.database.graphs
            result = await graphs.execute_deterministic(self.scope, "turn")
            conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
            await graphs.complete(self.scope, result, conversation, ObjectStore(self.database.settings, self.database.security))
            await self.rebind()
            if root != "turn":
                with self.assertRaises((PermissionError, ToolFailed)):
                    await graphs.execute_deterministic(self.scope, "turn")
                self.assertEqual(transitions, ["In Progress"])
                return
            destination = "Review" if review_only else "Done" if accepted else "Open"
            if edited:
                with self.assertRaises(RuntimeError):
                    await graphs.execute_deterministic(self.scope, "turn")
                self.assertEqual(transitions, ["In Progress", "Review"])
                self.assertEqual(len(comments), 2 if review_only else 3)
                return
            if uncertain:
                claims = self.database.target_claims
                with patch.object(claims, "reserve_once", wraps=claims.reserve_once) as reserve, self.assertRaises(RuntimeError):
                    await graphs.execute_deterministic(self.scope, "turn")
                reserve.assert_awaited_once()
                args = {k: v for k, v in reserve.await_args.kwargs.items() if k != "db"}
                repeated = await claims.reserve_once(replace(self.scope, turn_id="next"), **args)
                self.assertEqual(repeated.status, "already_reserved")
                args["intent"] = "youtrack_issue_stop"
                stopped = await claims.reserve_once(self.scope, **args)
                self.assertEqual(stopped.status, "already_reserved")
                self.assertEqual(transitions, ["In Progress", "Review"])
                self.assertEqual(len(comments), 1)
                return
            if lost:
                with self.assertRaises(RuntimeError):
                    await graphs.execute_deterministic(self.scope, "turn")
                with self.assertRaises(ToolFailed):
                    await graphs.recover_deterministic(self.scope, "turn")
            else:
                result = await graphs.execute_deterministic(self.scope, "turn")
                self.assertEqual(result.data["state"], destination)
                self.assertEqual(state["Agent Session"], "session" if review_only else "reviewer")
                if review_only:
                    self.assertIn("Live target behavior", result.data["remaining_verification"])
                self.assertEqual((await graphs.recover_deterministic(self.scope, "turn")).data, result.data)
            self.assertEqual(transitions, ["In Progress", "Review"] + ([] if review_only else [destination]))
            self.assertEqual(len(comments), 2 if review_only else 3)
            self.assertIn(decision.sha, comments[1]["text"])
            self.assertIn(decision.mr_url, comments[1]["text"])


class TrackerChainTests(TrackerFixture):
    async def test_select_only_no_match_reports_refusal_without_provider_write(self):
        self.project_issues = []
        args = {"query": "missing phrase", "create_if_missing": False}
        with self.assertRaisesRegex(ToolFailed, "No issue matched.*no write was sent"):
            await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_find_or_create", args,
                host_invocation=self.host("youtrack_issue_find_or_create", args, 1),
            )
        self.assertTrue(self.calls)
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.assertEqual(self.created_posts, 0)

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
        find_args = {"query": "created", "summary": "Created"}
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
              patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=AssertionError("provider")),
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
        with patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=AssertionError("provider")):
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
        with (patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=AssertionError("provider")),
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
        from app.integrations.youtrack import comment_result, safe_projection, scoped_comment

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


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class YouTrackClaimReadbackRetryTests(WorkFixture):
    def _effect(self, operation="youtrack_issue_claim", *, authorize=None):
        return SimpleNamespace(
            binding=SimpleNamespace(scope=self.scope, operation=operation, grant_id=self.grant.id),
            database=self.database, loop=asyncio.get_running_loop(),
            authorize=authorize or AsyncMock(), claim=AsyncMock(), prepare=AsyncMock(),
            record_progress=AsyncMock(), confirm_progress=AsyncMock(),
            acknowledge=AsyncMock(), observe=AsyncMock(),
        )

    def _credentials(self):
        return {
            "base_url": "https://youtrack.example.test", "token": self.credential,
            "project_ids": [PROJECT], "write": True,
        }

    def _issue_row(self, state):
        return {
            **issue(), "created": 1, "customFields": [
                {"name": name, "value": value} for name, value in state.items()
            ],
        }

    def _claim_request(self, *, on_after_get):
        path = f"/api/issues/{ISSUE}"
        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        comments = []
        posts = []
        stamped = False
        after_calls = 0
        total_requests = 0

        def request(method, url, params, body):
            nonlocal stamped, after_calls, total_requests
            total_requests += 1
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                self.assertEqual(url, path)
                if stamped:
                    after_calls += 1
                    on_after_get(after_calls)
                return self._issue_row(state)
            posts.append((method, url))
            if url == path + "/comments":
                row = {"id": "7-1", "created": 100000, "text": body["text"],
                       "author": {"id": "2-1"}, "updated": None, "deleted": False}
                comments.append(row)
                return row
            if url == "/api/commands":
                state["State"] = {"name": "In Progress"}
                return None
            self.assertEqual(url, path)
            state.update({item["name"]: item["value"] for item in body["customFields"]})
            stamped = True
            return None

        return request, posts, lambda: after_calls, lambda: total_requests

    async def test_claim_adopts_same_session_active_claim_without_writing(self):
        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        host = self.database.settings.installation_id
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Host": host, "Agent Session": self.scope.session_id,
        }
        comment = {
            "id": "7-5", "created": 100000, "updated": None, "deleted": False,
            "text": f"## Взял\n\n- **Кто:** taskonaut, сессия `{self.scope.session_id}`, `{host}`\n",
        }
        writes = []

        def request(method, url, params, body):
            if method == "GET":
                if url == path:
                    return self._issue_row(state)
                if url == path + "/comments":
                    return [comment]
                if url == "/api/issues":
                    return []
                raise AssertionError(url)
            writes.append((method, url))
            raise AssertionError("adopting an active claim must not write")

        effect = self._effect("youtrack_issue_claim")
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        with patch("agent_workspace.youtrack.transport.http_transport", return_value=request):
            result = await run_work_operation(effect, target, self._credentials(), shared_account=False)
        self.assertEqual(result["comment_id"], "7-5")
        self.assertEqual(result["state"], "In Progress")
        self.assertEqual(result["claim_turn_id"], self.scope.turn_id)
        self.assertEqual(writes, [])
        effect.claim.assert_not_awaited()
        effect.acknowledge.assert_not_awaited()
        effect.observe.assert_awaited_once_with(
            "confirmed", "current_state", result, host_result={"value": result},
        )

    async def test_claim_post_write_readback_retries_transient_get_without_repeating_post(self):
        from agent_workspace.youtrack.transport import TrackerError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        after_failures = [
            TrackerError(f"GET {path}: HTTP 503", http_status=503),
            TrackerError(f"GET {path}: deadline exceeded"),
        ]

        def on_after_get(_count):
            if after_failures:
                raise after_failures.pop(0)

        request, posts, _after_calls, total_requests = self._claim_request(on_after_get=on_after_get)
        effect = self._effect("youtrack_issue_claim")
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep):
            result = await run_work_operation(effect, target, self._credentials(), shared_account=False)
        self.assertEqual(result["state"], "In Progress")
        self.assertEqual(result["comment_id"], "7-1")
        self.assertEqual(posts, [("POST", path + "/comments"), ("POST", "/api/commands"), ("POST", path)])
        self.assertEqual(effect.authorize.await_count, total_requests())
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.5])
        effect.acknowledge.assert_awaited_once_with({"comment_id": "7-1"})
        effect.observe.assert_awaited_once_with("confirmed", "current_state", result)

    async def test_stop_post_write_comment_readback_retries_transient_get(self):
        from agent_workspace.youtrack.transport import TrackerError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        host = self.database.settings.installation_id
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Host": host, "Agent Session": "session",
        }
        comments = [{
            "id": "7-1", "created": 100000, "updated": None, "deleted": False,
            "text": "## Взял\n\n- **Кто:** сессия `session`\n",
        }]
        posts = []
        comment_read_failed = False
        total_requests = 0

        def request(method, url, params, body):
            nonlocal comment_read_failed, total_requests
            total_requests += 1
            if method == "GET":
                if url == path:
                    return self._issue_row(state)
                if url == path + "/comments":
                    return comments
                if url == f"{path}/comments/7-2":
                    if not comment_read_failed:
                        comment_read_failed = True
                        raise TrackerError(f"GET {url}: HTTP 502", http_status=502)
                    return comments[-1]
                raise AssertionError(url)
            posts.append((method, url))
            if url == "/api/commands":
                state["State"] = {"name": "Open"}
                return None
            if url == path:
                state.update({item["name"]: item["value"] for item in body["customFields"]})
                return None
            if url == path + "/comments":
                row = {"id": "7-2", "created": 200000, "text": body["text"],
                       "updated": None, "deleted": False}
                comments.append(row)
                return row
            raise AssertionError((method, url))

        effect = self._effect("youtrack_issue_stop")
        target = {
            "project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE,
            "state": "In Progress", "comment_id": "7-1", "claim_turn_id": "turn",
        }
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep):
            result = await run_work_operation(effect, target, self._credentials(), shared_account=False)
        self.assertEqual(result["state"], "Open")
        self.assertEqual(result["comment_id"], "7-2")
        self.assertEqual(posts, [("POST", "/api/commands"), ("POST", path), ("POST", path + "/comments")])
        self.assertEqual(effect.authorize.await_count, total_requests)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5])

    async def test_post_error_is_never_retried(self):
        from agent_workspace.youtrack.transport import TrackerError
        from app.connector_errors import ConnectorError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        state = {"State": {"name": "Open"}, "Agent": None, "Agent Host": None, "Agent Session": None}
        posts = []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                return self._issue_row(state)
            posts.append((method, url))
            raise TrackerError(f"POST {url}: HTTP 503", http_status=503)

        effect = self._effect("youtrack_issue_claim")
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep,
              self.assertRaises(ConnectorError) as caught):
            await run_work_operation(effect, target, self._credentials(), shared_account=False)
        self.assertEqual(posts, [("POST", path + "/comments")])
        sleep.assert_not_called()
        self.assertEqual(
            (caught.exception.dispatched, caught.exception.status_code, caught.exception.transient_category),
            (True, 503, "server_error"),
        )

    async def test_get_non_transient_status_and_authorize_revocation_fail_immediately(self):
        from agent_workspace.youtrack.transport import TrackerError, TrackerNotFound
        from app.connector_errors import ConnectorError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}

        def raise_error(error):
            def on_after_get(_count):
                raise error

            return on_after_get

        for status, error in (
            (403, TrackerError(f"GET {path}: HTTP 403", http_status=403)),
            (404, TrackerNotFound(f"GET {path}: HTTP 404", http_status=404)),
        ):
            with self.subTest(status=status):
                request, _posts, after_calls, _total = self._claim_request(on_after_get=raise_error(error))
                effect = self._effect("youtrack_issue_claim")
                with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
                      patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep,
                      self.assertRaises(ConnectorError) as caught):
                    await run_work_operation(effect, target, self._credentials(), shared_account=False)
                self.assertEqual(after_calls(), 1)
                sleep.assert_not_called()
                self.assertEqual(
                    (caught.exception.dispatched, caught.exception.status_code, caught.exception.transient_category),
                    (True, status, None),
                )

        # Revocation during retry backoff fails closed on re-authorization before the second GET.
        request, _posts, after_calls, _total = self._claim_request(
            on_after_get=raise_error(TrackerError(f"GET {path}: HTTP 503", http_status=503)),
        )

        async def authorize():
            if after_calls() >= 1:
                raise PermissionError("Grant revoked.")

        effect = self._effect("youtrack_issue_claim", authorize=AsyncMock(side_effect=authorize))
        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep,
              self.assertRaises(PermissionError)):
            await run_work_operation(effect, target, self._credentials(), shared_account=False)
        self.assertEqual(after_calls(), 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5])

    async def test_pre_dispatch_transient_get_preserves_not_dispatched_and_category(self):
        from agent_workspace.youtrack.transport import TrackerError
        from app.connector_errors import ConnectorError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        for category, error in (
            ("timeout", TrackerError(f"GET {path}: deadline exceeded")),
            ("network", TrackerError(f"GET {path}: transport failed")),
        ):
            with self.subTest(category=category):
                calls = []

                def request(method, url, params, body, err=error, log=calls):
                    log.append((method, url))
                    raise err

                effect = self._effect("youtrack_issue_claim")
                with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
                      patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep,
                      self.assertRaises(ConnectorError) as caught):
                    await run_work_operation(effect, target, self._credentials(), shared_account=False)
                self.assertEqual(calls, [("GET", path)])
                sleep.assert_not_called()
                self.assertEqual(
                    (caught.exception.dispatched, caught.exception.status_code, caught.exception.transient_category),
                    (False, None, category),
                )

    async def test_post_write_get_exhaustion_preserves_classification_and_retry_after_cap(self):
        from agent_workspace.youtrack.transport import TrackerError
        from app.connector_errors import ConnectorError

        from taskonaut.integrations.youtrack_claim import run_work_operation

        path = f"/api/issues/{ISSUE}"
        target = {"project": {"id": PROJECT}, "issue_id": ISSUE, "id_readable": READABLE}
        rate_limited = TrackerError(f"GET {path}: HTTP 429", http_status=429)
        rate_limited.retry_after = 10

        def raise_error(error):
            def on_after_get(_count):
                raise error

            return on_after_get

        for label, error, expected_attempts, expected_sleeps, expected_meta in (
            (
                "exhausted_503",
                TrackerError(f"GET {path}: HTTP 503", http_status=503),
                3, [0.5, 1.5], (True, 503, None, "server_error"),
            ),
            (
                "retry_after_over_cap",
                rate_limited,
                1, [], (True, 429, 10, "rate_limit"),
            ),
        ):
            with self.subTest(label=label):
                request, _posts, after_calls, _total = self._claim_request(on_after_get=raise_error(error))
                effect = self._effect("youtrack_issue_claim")
                with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
                      patch("taskonaut.integrations.youtrack_claim.time.sleep") as sleep,
                      self.assertRaises(ConnectorError) as caught):
                    await run_work_operation(effect, target, self._credentials(), shared_account=False)
                self.assertEqual(after_calls(), expected_attempts)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected_sleeps)
                self.assertEqual(
                    (caught.exception.dispatched, caught.exception.status_code,
                     caught.exception.retry_after, caught.exception.transient_category),
                    expected_meta,
                )


class FailedTurnClaimReleaseTests(unittest.IsolatedAsyncioTestCase):
    async def _probe(self, *, status="failed", pairs=None):
        from taskonaut.integrations.youtrack_claim import _failed_turn_unsent

        finished = datetime.now(UTC)
        root = SimpleNamespace(
            id="turn", status=status, result=None,
            error="The agent could not complete this turn.",
            finished_at=finished,
        )
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: pairs or [])))
        return await _failed_turn_unsent(db, root)

    async def test_only_terminal_requests_on_a_failed_turn_prove_release(self):
        finished = datetime.now(UTC)
        completed = SimpleNamespace(
            status="completed", created_at=finished - timedelta(seconds=2),
            finished_at=finished - timedelta(seconds=1),
        )
        failed = SimpleNamespace(
            status="failed", created_at=finished - timedelta(seconds=1), finished_at=finished,
        )
        self.assertTrue(await self._probe(
            pairs=[(completed, SimpleNamespace(status="completed")), (failed, None)],
        ))
        self.assertFalse(await self._probe(status="completed"))

    async def test_failed_turn_release_hands_unresolved_requests_to_interrupted_proof(self):
        finished = datetime.now(UTC)
        unknown = SimpleNamespace(
            status="unknown", created_at=finished - timedelta(seconds=1), finished_at=finished,
        )
        for label, pairs in (
            ("missing", []),
            ("unknown", [(unknown, None)]),
            ("pending_usage", [(SimpleNamespace(
                status="completed", created_at=finished - timedelta(seconds=1), finished_at=finished,
            ), SimpleNamespace(status="pending"))]),
        ):
            with self.subTest(label=label):
                self.assertFalse(await self._probe(pairs=pairs))
