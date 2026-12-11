"""Required execution capabilities are admitted or refused before inference."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConnectorToolRef,
    GraphPublication,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphDraft, AgentGraphPublication
from taskonaut.contracts import ExecutionContext, Grant, RunScope
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Connection, Event, Session, Turn, User
from taskonaut.product_automation_models import ProductAutomationOccurrence
from taskonaut.product_lifecycle import ProductRoleMiddleware
from taskonaut.runner_capacity import _resources
from taskonaut.runner_contracts import (
    PreparedRunnerSlot,
    RunnerBinding,
    RunnerScope,
)
from taskonaut.runner_probe import RUNNER_PROBE_PATH, RemoteRunnerProbe, remote_probe_for_role, runner_probe_routes
from taskonaut.security import Security
from taskonaut.settings import Settings

IMAGE = "runner@sha256:" + "a" * 64
SOURCE_SHA = "b" * 40
HELPERS = "c" * 64


def slot() -> PreparedRunnerSlot:
    return PreparedRunnerSlot(
        runner_id="runner", image=IMAGE, source_sha=SOURCE_SHA, storage_id="store",
        helpers_sha256=HELPERS, shell_url="http://runner.internal",
        projects_id="projects", downloads_id="downloads", home_id="home", journal_id="journal",
    )


def runner_control_fixture(directory: Path) -> Path:
    token = directory / "runner-token"
    token.write_text("test-runner-token\n")
    return token


def configure_shell_admission(settings: Settings) -> None:
    settings.runner_identity_token_file = runner_control_fixture(settings.data_dir)
    settings.runner_capacity = [slot()]


def binding(scope: RunnerScope) -> RunnerBinding:
    return RunnerBinding(
        runner_id="runner", scope=scope, image=IMAGE, source_sha=SOURCE_SHA,
        storage_id="store", helpers_sha256=HELPERS, shell_url="http://runner.internal",
        desktop_url=None,
    )


def tool_graph(tools: tuple, graph_id: str = "graph") -> AgentGraphDefinition:
    node = AgentNode(
        id="worker", label="Worker", selection=ModelSelection(model="test"), tools=tools,
        outcomes=("done",),
    )
    return AgentGraphDefinition(
        id=graph_id, name="Graph", entry_node_id=node.id, nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="done", target_node_id=None),),
    )


def revision(graph_id: str = "graph") -> AgentGraphPublication:
    return AgentGraphPublication(
        graph_id=graph_id, revision=1, definition="{}", digest="d" * 64, author_id="actor",
    )


def refusal(error: HTTPException) -> dict:
    assert isinstance(error.detail, dict)
    return error.detail


class CapabilityAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.directory = tempfile.TemporaryDirectory(prefix="graph-capability-")
        self.addCleanup(self.directory.cleanup)
        self.token = runner_control_fixture(Path(self.directory.name))
        self.security = Security(Fernet.generate_key())
        self.grant = Grant(id="grant", kind="gitlab", revision=1, credential="sealed")
        self.workspace_key = RunScope(
            "session", "turn", "actor", "test", [self.grant], "private", "web",
        ).workspace_key
        self.scope = RunnerScope(actor_id="actor", workspace_key=self.workspace_key)

    def settings(self, *, bindings=(), capacity=()) -> Settings:
        settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
            database_schema="",
            default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
            runner_bindings=list(bindings),
            runner_capacity=list(capacity),
            runner_identity_token_file=self.token,
        )
        settings.provision_models(("test",))
        return settings

    async def database(self, *, bindings=(), capacity=(), workspace=None, workspace_scope=None):
        settings = self.settings(bindings=bindings, capacity=capacity)
        database = Database(settings, self.security)
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Session(
                id="session", owner_id="actor", model="test", visibility="private", surface="web",
                status="running", workspace=json.dumps(workspace) if workspace is not None else None,
                workspace_scope=workspace_scope,
            ))
            db.add(Connection(
                id="grant", owner_id="actor", kind="gitlab", name="GitLab", credential="sealed",
                revision=1, enabled=True,
            ))
            await db.flush()
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", model="test", status="running",
                request_key="turn", request_fingerprint="turn", prompt=self.security.seal(""),
                workflow_id="turn", connections='["grant"]',
            ))
            await db.flush()
            session = await db.get(Session, "session")
            assert session is not None
            session.active_turn = "turn"
        self.addAsyncCleanup(database.engine.dispose)
        return database

    async def admit(self, database, definition, *, grants=None):
        async with database.sessions.begin() as db:
            if await db.get(AgentGraphDraft, definition.id) is None:
                db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
                await db.flush()
            return await database.graphs.admit(
                db, await db.get(Turn, "turn"), revision(definition.id), definition,
                grants=grants if grants is not None else [self.grant],
                context=ExecutionContext("private", "web"),
            )

    async def refuse(self, database, definition, *, grants=None) -> dict:
        with self.assertRaises(HTTPException) as caught:
            async with database.sessions.begin() as db:
                if await db.get(AgentGraphDraft, definition.id) is None:
                    db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
                    await db.flush()
                await database.graphs.admit(
                    db, await db.get(Turn, "turn"), revision(definition.id), definition,
                    grants=grants if grants is not None else [self.grant],
                    context=ExecutionContext("private", "web"),
                )
        self.assertEqual(caught.exception.status_code, 409)
        return refusal(caught.exception)

    async def test_required_connector_tool_is_admitted_from_current_grant(self):
        database = await self.database()
        report = await self.admit(database, tool_graph((
            ConnectorToolRef(operation="gitlab_projects", required=True),
        )))
        state = report.capabilities[0]
        self.assertTrue(state.required)
        self.assertTrue(state.admissible)
        self.assertEqual((state.grant_id, state.grant_revision), ("grant", 1))
        self.assertIsNone(report.runner)
        self.assertEqual(report.blocked_operations, ())

    async def test_same_provider_requires_explicit_grant_and_keeps_serialization(self):
        database = await self.database()
        sibling = Grant(id="sibling", kind="gitlab", revision=3, credential="sealed")
        unpinned = ConnectorToolRef(operation="gitlab_projects", required=True)
        self.assertNotIn("grant_id", unpinned.model_dump(mode="json"))
        report = await self.admit(database, tool_graph((unpinned,)), grants=[self.grant])
        self.assertEqual(report.capabilities[0].grant_id, "grant")
        refusal = await self.refuse(database, tool_graph((unpinned,)), grants=[self.grant, sibling])
        self.assertEqual(refusal["reason"], "missing_grant")
        pinned = ConnectorToolRef(operation="gitlab_projects", grant_id="sibling", required=True)
        database = await self.database()
        report = await self.admit(database, tool_graph((pinned,)), grants=[self.grant, sibling])
        self.assertEqual((report.capabilities[0].grant_id, report.capabilities[0].grant_revision), ("sibling", 3))
        await self.refuse(database, tool_graph((pinned,)), grants=[self.grant])

    async def test_read_only_connector_admits_without_any_runner(self):
        database = await self.database()
        report = await self.admit(database, tool_graph((
            ConnectorToolRef(operation="gitlab_projects", required=True),
        )))
        self.assertIsNone(report.runner)
        async with database.sessions() as db:
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "turn"))

    async def test_missing_required_tool_refuses_before_admission(self):
        database = await self.database()
        with patch.object(
            database.graphs, "builtin_snapshot", side_effect=PermissionError("The native tool has no unique static definition."),
        ):
            detail = await self.refuse(database, tool_graph((
                BuiltinToolRef(name="shell", required=True),
            )))
        self.assertEqual(detail["kind"], "capability_admission_refused")
        self.assertEqual(detail["reason"], "missing_tool")
        self.assertEqual(detail["operation"], "shell")
        async with database.sessions() as db:
            self.assertIsNone(await db.get(AgentGraphAdmission, "turn"))

    async def test_optional_missing_tool_stays_optional_and_exposes_inadmissibility(self):
        database = await self.database()
        with patch.object(database.graphs, "builtin_snapshot", side_effect=PermissionError("unavailable")):
            report = await self.admit(database, tool_graph((
                BuiltinToolRef(name="shell", required=False),
            )))
        state = report.capabilities[0]
        self.assertFalse(state.required)
        self.assertFalse(state.admissible)
        self.assertEqual(state.reason, "missing_tool")
        self.assertIn("shell", report.blocked_operations)
        async with database.sessions() as db:
            retained = await database.graphs.capability_report(db, "turn")
        assert retained is not None
        self.assertEqual(retained.capabilities, report.capabilities)

    async def test_retired_memory_tools_in_saved_publications(self):
        for name in ("read_memory", "search_memory"):
            for required in (False, True):
                with self.subTest(name=name, required=required):
                    database = await self.database()
                    definition = tool_graph((
                        BuiltinToolRef(name=name, required=required),
                        ConnectorToolRef(operation="gitlab_projects", required=True),
                    ))
                    row = revision()
                    row.definition = definition.model_dump_json()
                    from taskonaut.models import now
                    row.created_at = now()
                    saved = database.graphs.publication(row).definition
                    self.assertEqual(saved.nodes[0].tools[0].name, name)
                    if required:
                        detail = await self.refuse(database, saved)
                        self.assertEqual((detail["operation"], detail["reason"]), (name, "missing_tool"))
                    else:
                        report = await self.admit(database, saved)
                        state = next(state for state in report.capabilities if state.operation == name)
                        self.assertFalse(state.admissible)
                        self.assertEqual(state.reason, "missing_tool")
                        self.assertTrue(any(state.operation == "gitlab_projects" and state.admissible
                                            for state in report.capabilities))

    async def test_graph_tool_catalog_omits_retired_memory(self):
        from taskonaut.agent_graph_api import routes
        database = await self.database()
        router = routes(SimpleNamespace(database=database), lambda: None)
        endpoint = next(route.endpoint for route in router.routes if route.path == "/api/agent-graphs/tools")
        tools = await endpoint(User(id="admin", username="admin", display_name="Admin",
                                    password="unused", role="admin", enabled=True))
        names = {tool.name for tool in tools if tool.kind == "builtin"}
        self.assertIn("read_file", names)
        self.assertTrue(names.isdisjoint({"read_memory", "search_memory"}))

    async def test_required_computer_tool_without_runner_refuses(self):
        database = await self.database()
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
        ):
            detail = await self.refuse(database, tool_graph((
                BuiltinToolRef(name="shell", required=True),
            )))
        self.assertEqual(detail["reason"], "runner_unavailable")
        self.assertEqual(detail["operation"], "shell")

    async def test_required_computer_tool_admits_configured_identity_and_storage(self):
        database = await self.database(capacity=(slot(),))
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
        ):
            report = await self.admit(database, tool_graph((
                BuiltinToolRef(name="shell", required=True),
            )))
        assert report.runner is not None
        self.assertTrue(report.runner.admissible)
        self.assertEqual(report.runner.modes, ("shell",))
        assert report.runner.identity is not None
        self.assertEqual((report.runner.identity.image, report.runner.identity.storage_id), (IMAGE, "store"))
        self.assertTrue(report.capabilities[0].admissible)

    async def test_split_role_seals_worker_runner_capability_without_a_visible_turn(self):
        worker = Database(self.settings(capacity=(slot(),)), self.security)
        self.addAsyncCleanup(worker.engine.dispose)
        async with worker.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        secret = Fernet.generate_key().decode()
        app = FastAPI()
        app.include_router(runner_probe_routes(worker, "installation", secret))
        wire = httpx.ASGITransport(app=app)
        self.assertNotIn(RUNNER_PROBE_PATH, app.openapi()["paths"])
        async with httpx.AsyncClient(transport=wire, base_url="http://worker") as client:
            self.assertEqual((await client.post(RUNNER_PROBE_PATH)).status_code, 403)
        edge = ProductRoleMiddleware(app, SimpleNamespace(role="api", healthy=True, headers=dict))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=edge), base_url="http://api") as client:
            self.assertEqual((await client.post(RUNNER_PROBE_PATH)).status_code, 404)
        for role in ("api", "coordinator"):
            caller = await self.database()
            caller.settings.runner_identity_token_file = None
            caller.graphs.remote_runner_probe = remote_probe_for_role(role, "installation", secret, transport=wire)
            with patch.object(
                caller.graphs, "builtin_snapshot",
                return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
            ):
                report = await self.admit(caller, tool_graph((BuiltinToolRef(name="shell", required=True),)))
            self.assertTrue(report.capabilities[0].admissible)
            assert report.runner is not None
            self.assertEqual(report.runner.identity, slot().identity_for(self.scope).identity)
            self.assertEqual(report.runner.modes, ("shell",))
            async with caller.sessions() as db:
                self.assertEqual(await caller.graphs.capability_report(db, "turn"), report)
        async with worker.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Event)), 0)
        wrong = RemoteRunnerProbe("other-installation", secret, transport=wire)
        refused = await wrong.capability(
            "session", self.scope, modes=("shell",), required=False, workspace=None, workspace_scope=None,
        )
        self.assertFalse(refused.admissible)
        self.assertEqual(refused.reason, "runner_unavailable")
        self.assertIsNone(refused.identity)

    async def test_worker_probe_rejects_a_response_for_another_request(self):
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={
            "proof_sha256": "0" * 64,
            "admission": {"required": False, "admissible": False, "modes": ["shell"], "reason": "runner_unavailable"},
        }))
        probe = RemoteRunnerProbe("installation", Fernet.generate_key().decode(), transport=transport)
        with self.assertRaises(HTTPException) as caught:
            await probe.capability(
                "session", self.scope, modes=("shell",), required=False, workspace=None, workspace_scope=None,
            )
        self.assertEqual(caught.exception.status_code, 503)

    async def test_optional_unavailable_runner_stays_optional(self):
        database = await self.database()
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
        ):
            report = await self.admit(database, tool_graph((
                BuiltinToolRef(name="shell", required=False),
            )))
        assert report.runner is not None
        self.assertFalse(report.runner.required)
        self.assertFalse(report.runner.admissible)
        self.assertEqual(report.capabilities[0].reason, "runner_unavailable")
        self.assertEqual(report.blocked_operations, ("shell",))
        async with database.sessions() as db:
            retained = await database.graphs.capability_report(db, "turn")
        self.assertEqual(retained, report)

    async def test_required_desktop_mode_is_refused_when_unsupported(self):
        database = await self.database(capacity=(slot(),))
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="desktop_read"), "owner", "e" * 64),
        ):
            detail = await self.refuse(database, tool_graph((
                BuiltinToolRef(name="desktop_read", required=True),
            )))
        self.assertEqual(detail["reason"], "unsupported_mode")

    async def test_wrong_workspace_scope_refuses(self):
        database = await self.database(
            bindings=(binding(self.scope),),
            workspace={"provider": "runner", "id": "runner:store"},
            workspace_scope="f" * 64,
        )
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
        ):
            detail = await self.refuse(database, tool_graph((
                BuiltinToolRef(name="shell", required=True),
            )))
        self.assertEqual(detail["reason"], "wrong_scope")

    async def test_busy_capacity_refuses(self):
        capacity = (slot(),)
        database = await self.database(capacity=capacity)
        async with database.sessions.begin() as db:
            db.add_all([
                Event(
                    session_id="session", turn_id="turn", kind="runner_reservation",
                    identity=identity, content="reserved",
                )
                for identity in _resources(capacity[0])
            ])
        with patch.object(
            database.graphs, "builtin_snapshot",
            return_value=(SimpleNamespace(name="shell"), "owner", "e" * 64),
        ):
            detail = await self.refuse(database, tool_graph((
                BuiltinToolRef(name="shell", required=True),
            )))
        self.assertEqual(detail["reason"], "capacity_exhausted")

    async def test_grant_revision_change_invalidates_the_prior_binding(self):
        database = await self.database()
        await self.admit(database, tool_graph((
            ConnectorToolRef(operation="gitlab_projects", required=True),
        )))
        async with database.sessions() as db:
            graph_binding, _ = await database.graphs.binding(db, "turn")
        scope = RunScope(
            "session", "turn", "actor", "test", [self.grant], "private", "web", graph=graph_binding,
        )
        async with database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            assert connection is not None
            connection.revision = 2
        with self.assertRaises(PermissionError):
            await database.authorize_scope(scope)


class HistoricalToolDigestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-historical-tool-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:", product_mode="standalone",
            database_schema="", default_model="test",
        )
        self.database = Database(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(self.database.engine.dispose)

    def test_new_required_marker_does_not_change_a_historical_digest(self):
        from taskonaut.agent_graph_contracts import (
            AgentGraphDefinition,
            GraphPortable,
            persisted_content_digest,
        )

        historical = {
            "id": "example", "name": "Example", "entry_node_id": "worker",
            "nodes": [{
                "id": "worker", "label": "Worker", "selection": {"model": "test", "effort": None},
                "instructions": "", "tools": [{"kind": "connector", "operation": "gitlab_projects"}],
                "outcomes": ["done"],
                "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
            }],
            "edges": [{"id": "end", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None}],
            "limits": {"visits": 32, "transitions": 32, "model_steps": 100, "inference_requests": 100,
                       "tool_calls": 256, "deadline_seconds": 3600},
            "allow_entry_override": False, "system_policy": "native-v1",
        }
        digest = persisted_content_digest(json.dumps(historical))
        parsed = AgentGraphDefinition.model_validate(historical)
        self.assertIs(parsed.nodes[0].tools[0].required, False)  # type: ignore[attr-defined]
        self.assertIn('"required":false', parsed.model_dump_json())
        self.assertEqual(persisted_content_digest(json.dumps(historical)), digest)
        portable = GraphPortable(definition=historical, digest=digest)
        self.assertEqual(portable.definition, historical)
        from taskonaut.agent_graph_contracts import GraphReference

        publication = GraphPublication(
            graph=GraphReference(id="example", revision=1), digest=digest, definition=parsed,
            author_id="original", created_at="2026-01-01T00:00:00+00:00",
        )
        payload = publication.model_dump(mode="json")
        self.assertEqual(payload["digest"], digest)
        self.assertIs(payload["definition"]["nodes"][0]["tools"][0]["required"], False)

    async def test_published_export_keeps_the_authored_shape(self):
        from taskonaut.agent_graph_contracts import GraphReference, persisted_content_digest
        from taskonaut.agent_graph_models import AgentGraphDraft, AgentGraphPublication

        historical = {
            "id": "example", "name": "Example", "entry_node_id": "worker",
            "nodes": [{
                "id": "worker", "label": "Worker", "selection": {"model": "test", "effort": None},
                "instructions": "", "tools": [{"kind": "builtin", "name": "read_file"}],
                "outcomes": ["done"],
                "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
            }],
            "edges": [{"id": "end", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None}],
            "limits": {"visits": 32, "transitions": 32, "model_steps": 100, "inference_requests": 100,
                       "tool_calls": 256, "deadline_seconds": 3600},
            "allow_entry_override": False, "system_policy": "native-v1",
        }
        digest = persisted_content_digest(json.dumps(historical))
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDraft(id="example", version=2, definition=json.dumps(historical), published_revision=1))
            db.add(AgentGraphPublication(
                graph_id="example", revision=1, definition=json.dumps(historical), digest=digest,
                author_id="original",
            ))
        async with self.database.sessions() as db:
            exported = await self.database.graphs.export_document(db, GraphReference(id="example", revision=1))
            publication = self.database.graphs.publication(
                await self.database.graphs.published(db, GraphReference(id="example", revision=1)),
            )
        self.assertEqual(exported.digest, digest)
        self.assertEqual(exported.definition, historical)
        self.assertNotIn("required", exported.definition["nodes"][0]["tools"][0])
        self.assertEqual(publication.digest, digest)
        self.assertIs(publication.definition.nodes[0].tools[0].required, False)  # type: ignore[attr-defined]
        self.assertIn('"required":false', publication.definition.model_dump_json())
