"""Narrow duplicate closure through WorkClient.close and its refusal boundaries."""

import asyncio
import copy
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

from app.connector_errors import ConnectorError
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
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.integrations.youtrack_duplicate import (
    check_close_duplicate_dispatch,
    validate_close_duplicate_node,
)

INSTANCE = "20000000-0000-4000-8000-000000000001"
PROJECT = "0-1"
ISSUE = "9-9"
READABLE = "ABC-1"
CANONICAL = "CAN-2"
CANONICAL_ID = "9-8"
ORIGINAL = "original"
CLAIM_COMMENT = "7-20"
RELEASE_COMMENT = "7-25"
CLOSE_COMMENT = "7-30"
HOST = "qa-taskonaut"
RELEASE_CREATED = 50


def created_issue():
    return {
        "id": ISSUE, "idReadable": READABLE, "project": {"id": PROJECT},
        "summary": "Duplicate", "description": "Body", "created": 1, "updated": 5,
        "url": f"https://youtrack.example.test/issue/{READABLE}",
    }


def claim_text():
    return (
        "## Взял\n\n- **Кто:** taskonaut, сессия `original`, `qa-taskonaut`\n"
        "- **Что делаю в этот заход:** Duplicate\n- **К какому критерию выхода:** Close"
    )


def release_text():
    return (
        "## Остановился\n\n- **Кто:** сессия `original`\n- **Сделано:** Duplicate\n"
        "- **Не сделано:** Close\n- **Продолжать с:** Close the duplicate"
    )


class DuplicateCloseFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="youtrack-duplicate-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.store = Store(self.directory)
        settings = Settings(
            _env_file=None, data_dir=self.directory,
            database_url=f"sqlite+aiosqlite:///{self.store.path}",
            product_mode="standalone", database_schema="",
            installation_id=HOST,
        )
        self.database = Database(settings, security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        def require(_request, *, mutation=False, admin=False):
            return {"id": "actor", "role": "admin"}

        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(), require=require,
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        identity = SimpleNamespace(schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock())
        product = SimpleNamespace(
            store_proxy=self.store, security=source_security,
            settings=source_settings, identity=identity,
        )
        self.service = ProductConnections(product, self.database)
        self.database.product_connections = self.service
        instance = seed_instance(self.store, "youtrack", INSTANCE, "Projects")
        connect(self.store, self.service.security, instance, {
            "base_url": "https://youtrack.example.test", "token": secrets.token_urlsafe(32),
            "project_ids": [PROJECT], "write": True, "kind": "personal",
        }, "Connected YouTrack")
        self.grant, = await catalog_grants(self.service, "actor", INSTANCE)
        self.database.settings.installation_id = HOST
        self.database.settings.youtrack_claim_grant = self.grant.id
        self.grant, = await catalog_grants(self.service, "actor", INSTANCE)
        self.scope = replace(
            RunScope(ORIGINAL, "turn", "actor", "test", grants=[self.grant]),
            visibility="private",
        )
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", status="idle"))
            db.add(Session(id=ORIGINAL, owner_id="actor", model="test", visibility="private",
                           status="running", active_turn="turn", workspace_scope=self.scope.workspace_key))
            await db.flush()
            db.add(Turn(id="turn", session_id=ORIGINAL, actor_id="actor", model="test", status="running",
                        request_key="request", request_fingerprint="request", prompt="test",
                        workflow_id="turn", connections=json.dumps([self.grant.id])))
            for turn_id in ("original-turn-1", "original-turn-2"):
                db.add(Turn(id=turn_id, session_id=ORIGINAL, actor_id="actor", model="test", status="completed",
                            request_key=turn_id, request_fingerprint=turn_id, prompt="original",
                            workflow_id=turn_id, connections=json.dumps([self.grant.id])))
        self.provider_calls = []
        self.comments = [
            {"id": CLAIM_COMMENT, "text": claim_text(), "created": 20, "updated": None, "deleted": False},
            {"id": RELEASE_COMMENT, "text": release_text(), "created": RELEASE_CREATED,
             "updated": None, "deleted": False},
        ]
        self.issue_state = {
            "id": ISSUE, "idReadable": READABLE, "project": {"id": PROJECT},
            "summary": "Duplicate", "description": "Body", "created": 1,
            "updated": RELEASE_CREATED,
            "customFields": [
                {"name": name, "value": {"name": value} if name == "State" else value,
                 "projectCustomField": {"field": {"id": name}}}
                for name, value in (
                    ("State", "Open"), ("Agent", "taskonaut"),
                    ("Agent Session", ORIGINAL), ("Agent Host", HOST),
                )
            ],
        }
        self.canonical_state = {
            "id": CANONICAL_ID, "idReadable": CANONICAL, "project": {"id": PROJECT},
        }
        self.fail_comment_post = False
        self.comment_reads = 0
        self.inject_intervening_comment = False
        self.activities = []
        self.activity_queries = []
        self.transition_advances_revision = True
        self.transition_updated_timestamp = None
        self.record_transition_activity = True
        self.transition_activity_timestamp = None
        self.record_resolved_companion = True
        self.companion_timestamp_delta = 0
        self.companion_field_id = "resolved date"
        self.extra_post_transition_activity = False
        self.extra_tag_activity = False
        self.seed_receipts()

    def evidence(self, operation, *, scope_turn, dispatch, value, ack=None, phase="dispatch_claimed",
                 desired=None):
        binding = ConnectorBinding(
            scope=RunScope(ORIGINAL, scope_turn, "actor", "test", grants=[self.grant]),
            operation=operation, grant_id=self.grant.id, run_id=f"{scope_turn}:visit:1",
            call_id="visit_1", input_id=scope_turn,
        )
        return ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase=phase,
            dispatch=ConnectorDispatch(
                method="POST", path=dispatch[0], payload=dispatch[1], before=dispatch[2],
                desired=desired or dispatch[3], claimed_at="2026-12-15T12:00:00+00:00",
            ),
            acknowledgement=ack,
            observations=[ConnectorObservation(
                outcome="confirmed", basis="current_state",
                observed_at="2026-12-15T12:00:00+00:00",
            )],
            readbacks=[value],
            host_result={"value": value},
        )

    def seed_receipts(self):
        creation_issue = created_issue()
        creation_result = {
            "issue_id": ISSUE, "id_readable": READABLE, "project": {"id": PROJECT},
            "created": True, "issue": creation_issue,
        }
        creation = self.evidence(
            "youtrack_issue_find_or_create", scope_turn="original-turn-1",
            dispatch=("issues", {"project": {"id": PROJECT}, "summary": "Duplicate"}, None,
                      {"project": {"id": PROJECT}, "summary": "Duplicate"}),
            value=creation_issue,
        )
        creation.host_result = {"value": creation_result}
        claim_result = {
            "issue_id": ISSUE, "id_readable": READABLE, "project": {"id": PROJECT},
            "state": "In Progress", "session_id": ORIGINAL, "comment_id": CLAIM_COMMENT,
            "claim_turn_id": "original-turn-2",
        }
        claim = self.evidence(
            "youtrack_issue_claim", scope_turn="original-turn-2",
            dispatch=(f"/api/issues/{ISSUE}/comments", {"text": claim_text()},
                      {"issue_id": ISSUE, "project_id": PROJECT},
                      {"Agent": "taskonaut", "Agent Session": ORIGINAL, "Agent Host": HOST,
                       "State": "In Progress"}),
            value=claim_result,
        )
        claim.acknowledgement = {"comment_id": CLAIM_COMMENT}
        release_result = {
            "issue_id": ISSUE, "id_readable": READABLE, "project": {"id": PROJECT},
            "state": "Open", "session_id": ORIGINAL, "comment_id": RELEASE_COMMENT,
        }
        release = self.evidence(
            "youtrack_issue_stop", scope_turn="original-turn-2",
            dispatch=("/api/commands",
                      {"query": "State: Open", "issues": [{"id": ISSUE}], "silent": True},
                      {"issue_id": ISSUE, "project_id": PROJECT},
                      {"Agent": "taskonaut", "Agent Session": ORIGINAL, "Agent Host": HOST,
                       "State": "Open"}),
            value=release_result,
        )
        release.acknowledgement = {"comment_id": RELEASE_COMMENT}
        self.receipts = {
            "creation": ("creation", "original-turn-1", "youtrack_issue_find_or_create",
                         creation, "2026-12-15T12:00:01+00:00"),
            "claim": ("claim", "original-turn-2", "youtrack_issue_claim",
                      claim, "2026-12-15T12:00:02+00:00"),
            "release": ("release", "original-turn-2", "youtrack_issue_stop",
                        release, "2026-12-15T12:00:03+00:00"),
        }

    async def write_receipts(self, *, omit=()):
        async with self.database.sessions.begin() as db:
            for key, (identity, turn_id, operation, evidence, settled) in self.receipts.items():
                if key in omit:
                    continue
                db.add(Effect(
                    id=identity, session_id=ORIGINAL, turn_id=turn_id, actor_id="actor",
                    tool_name=scoped_operation_name("youtrack", self.grant.id, operation),
                    arguments=self.database.security.seal("{}"), fingerprint="f" * 64,
                    state="confirmed", settled_at=settled,
                    resolution=self.database.security.seal(evidence.model_dump_json()),
                ))

    def graph(self, *, inputs=None, parameters=()):
        node = DeterministicNode(
            id="close", label="Close duplicate", operation="youtrack_issue_close_duplicate",
            grant_id=self.grant.id,
            inputs=inputs or {
                "issue_id": LiteralBinding(value=ISSUE),
                "canonical_issue_id": LiteralBinding(value=CANONICAL),
                "original_session_id": LiteralBinding(value=ORIGINAL),
            },
            outputs=("state", "comment_id"), outcomes=("success",),
        )
        return AgentGraphDefinition(
            id="duplicate-close", name="Duplicate close", entry_node_id="close", nodes=(node,),
            parameters=parameters,
            edges=(AgentEdge(id="close-end", source_node_id="close", on_outcome="success",
                             target_node_id=None),),
        )

    async def admit(self, definition=None):
        definition = definition or self.graph()
        self.database.graphs.validate(definition, self.user)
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
            db.add(AgentGraphRun(turn_id="turn", node_id="close", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="close",
                                   started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)

    def request(self, method, url, params, body):
        self.provider_calls.append((method, url))
        if method == "GET" and url == f"/api/issues/{ISSUE}":
            return copy.deepcopy(self.issue_state)
        if method == "GET" and url == f"/api/issues/{CANONICAL}":
            return copy.deepcopy(self.canonical_state)
        if method == "GET" and url == f"/api/issues/{ISSUE}/activities":
            self.activity_queries.append(copy.deepcopy(params or {}))
            requested = set((params or {}).get("categories", "").split(","))
            return copy.deepcopy([
                row for row in self.activities
                if (row.get("category") or {}).get("id") in requested
            ])
        if method == "GET" and url == f"/api/issues/{ISSUE}/comments":
            self.comment_reads += 1
            if self.inject_intervening_comment and self.comment_reads == 3:
                self.comments.append({
                    "id": "7-29", "text": "Intervening edit", "created": RELEASE_CREATED + 1,
                    "updated": None, "deleted": False,
                })
            return copy.deepcopy(self.comments)
        if method == "GET" and url.startswith(f"/api/issues/{ISSUE}/comments/"):
            identity = url.rsplit("/", 1)[1]
            return copy.deepcopy(next(row for row in self.comments if row["id"] == identity))
        if method == "POST" and url == f"/api/issues/{ISSUE}/comments":
            if self.fail_comment_post:
                from agent_workspace.youtrack.transport import TrackerError

                raise TrackerError("simulated lost response")
            row = {"id": CLOSE_COMMENT, "text": body["text"], "created": 60,
                   "updated": None, "deleted": False}
            self.comments.append(row)
            self.issue_state["updated"] = 60
            self.activities.append({
                "id": "9-7", "timestamp": row["created"], "$type": "CommentActivityItem",
                "category": {"id": "CommentsCategory"},
                "added": [{"id": row["id"], "created": row["created"]}],
                "target": {"id": row["id"]}, "removed": [],
            })
            return {"id": row["id"], "created": row["created"]}
        if method == "POST" and url == "/api/commands":
            destination = body["query"].removeprefix("State: ")
            for field in self.issue_state["customFields"]:
                if field["name"] == "State":
                    field["value"] = {"name": destination}
            if self.transition_advances_revision:
                self.issue_state["updated"] = (
                    self.transition_updated_timestamp
                    if self.transition_updated_timestamp is not None else 61
                )
            if self.record_transition_activity:
                activity_timestamp = (
                    self.transition_activity_timestamp
                    if self.transition_activity_timestamp is not None else 61
                )
                self.activities.append({
                    "id": "9-8", "timestamp": activity_timestamp,
                    "$type": "CustomFieldActivityItem", "category": {"id": "CustomFieldCategory"},
                    "field": {"id": "State"},
                    "added": [{"name": destination}], "removed": [{"name": "Open"}],
                })
                if destination == "Closed" and self.record_resolved_companion:
                    self.activities.append({
                        "id": "9-8r",
                        "timestamp": activity_timestamp + self.companion_timestamp_delta,
                        "$type": "IssueResolvedActivityItem",
                        "category": {"id": "IssueResolvedCategory"},
                        "field": {"id": self.companion_field_id, "name": "resolved date"},
                        "added": activity_timestamp, "removed": None,
                        "target": {"id": ISSUE},
                    })
            if self.extra_post_transition_activity:
                self.issue_state["updated"] = 62
                self.activities.append({
                    "id": "9-9", "timestamp": 62, "$type": "CustomFieldActivityItem",
                    "category": {"id": "SummaryCategory"}, "field": {"id": "Summary"},
                    "added": [{"name": "Edited"}], "removed": [],
                })
            if self.extra_tag_activity:
                self.activities.append({
                    "id": "9-tag", "timestamp": 61, "$type": "TagsActivityItem",
                    "category": {"id": "TagsCategory"},
                    "added": [{"name": "regression-tag"}], "removed": [],
                })
            return None
        if method == "POST" and url == f"/api/issues/{ISSUE}":
            values = {item["name"]: item["value"] for item in body["customFields"]}
            for field in self.issue_state["customFields"]:
                if field["name"] in values:
                    field["value"] = values[field["name"]]
            self.issue_state["updated"] = 62
            return copy.deepcopy(self.issue_state)
        raise AssertionError(f"Unexpected synthetic YouTrack path {method} {url}")

    async def execute(self):
        await self.write_receipts()
        await self.admit()
        with (
            patch("taskonaut.runtime.current",
                  return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request),
        ):
            return await self.database.graphs.execute_deterministic(self.scope, "turn")

    async def execute_direct(self):
        await self.write_receipts()
        await self.admit()
        args = {
            "issue_id": ISSUE,
            "canonical_issue_id": CANONICAL,
            "original_session_id": ORIGINAL,
        }
        host = HostInvocation(
            self.scope.root_run_id, "visit_1", "turn",
            scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_close_duplicate"),
            args,
        )
        with (
            patch("taskonaut.runtime.current",
                  return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request),
        ):
            return await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_close_duplicate", args,
                host_invocation=host,
            )

    async def assert_provider_refusal(self, pattern):
        with self.assertRaisesRegex(ToolFailed, pattern):
            await self.execute_direct()
        self.assertNotIn(("POST", f"/api/issues/{ISSUE}/comments"), self.provider_calls)

    async def assert_no_stamp_refusal(self, pattern):
        with self.assertRaisesRegex(ToolFailed, pattern):
            await self.execute_direct()
        self.assertNotIn(("POST", f"/api/issues/{ISSUE}"), self.provider_calls)


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class DuplicateCloseSuccessTests(DuplicateCloseFixture):
    async def test_closes_released_duplicate_with_canonical_key_and_workclient_close(self):
        result = await self.execute()
        self.assertEqual(result.data["state"], "Closed")
        self.assertEqual(result.data["canonical_key"], CANONICAL)
        self.assertEqual(result.data["comment_id"], CLOSE_COMMENT)
        self.assertIn(CANONICAL, self.comments[-1]["text"])
        self.assertIn("## Закрыто", self.comments[-1]["text"])
        self.assertIn(
            ("POST", f"/api/issues/{ISSUE}/comments"),
            self.provider_calls,
        )
        self.assertIn(("POST", "/api/commands"), self.provider_calls)
        self.assertIn(("POST", f"/api/issues/{ISSUE}"), self.provider_calls)
        fields = {field["name"]: field["value"] for field in self.issue_state["customFields"]}
        self.assertEqual(fields["State"], {"name": "Closed"})
        self.assertEqual(fields["Agent Session"], ORIGINAL)
        async with self.database.sessions() as db:
            effect = await db.get(Effect, next(
                row.id for row in (await db.scalars(select(Effect).where(
                    Effect.session_id == ORIGINAL,
                    Effect.tool_name == scoped_operation_name(
                        "youtrack", self.grant.id, "youtrack_issue_close_duplicate",
                    ),
                ))).all()
            ))
        self.assertEqual(effect.state, "confirmed")
        requested = set(self.activity_queries[-1]["categories"].split(","))
        for category in (
            "CommentsCategory", "CustomFieldCategory", "DescriptionCategory",
            "SummaryCategory", "LinksCategory", "AttachmentsCategory", "TagsCategory",
            "IssueResolvedCategory",
        ):
            self.assertIn(category, requested)

    async def test_accepts_verified_issue_resolved_companion_without_it(self):
        self.record_resolved_companion = False
        result = await self.execute()
        self.assertEqual(result.data["state"], "Closed")

    async def test_accepts_provider_updated_lagging_transition_activity_timestamp(self):
        self.transition_activity_timestamp = 62
        result = await self.execute()
        self.assertEqual(result.data["state"], "Closed")

    async def test_provider_refusals_do_not_dispatch_a_write(self):
        self.issue_state["summary"] = "Edited"
        await self.assert_provider_refusal("intervening edits")


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class DuplicateCloseRefusalTests(DuplicateCloseFixture):
    async def assert_refused(self, pattern):
        with self.assertRaisesRegex((PermissionError, RuntimeError, ToolFailed), pattern):
            await self.execute()
        self.assertNotIn(("POST", f"/api/issues/{ISSUE}/comments"), self.provider_calls)

    async def test_validation_requires_literals_or_declared_root_string_parameters(self):
        literal_inputs = {
            "issue_id": LiteralBinding(value=ISSUE),
            "canonical_issue_id": LiteralBinding(value=CANONICAL),
            "original_session_id": LiteralBinding(value=ORIGINAL),
        }
        definition = self.graph(inputs=literal_inputs)
        node = definition.node("close")
        validate_close_duplicate_node(definition, node)
        for key, binding in (
            ("issue_id", InputBinding(key="prompt")),
            ("canonical_issue_id", InputBinding(key="event_body")),
            ("original_session_id", ReferenceBinding(node_id="other", field="issue")),
            ("issue_id", LiteralBinding(value=9)),
        ):
            with self.subTest(key=key, binding=binding):
                candidate = SimpleNamespace(inputs={**literal_inputs, key: binding})
                with self.assertRaisesRegex(ValueError, "Duplicate closure"):
                    validate_close_duplicate_node(definition, candidate)
        parameter = GraphParameter(key="duplicate_issue", label="Duplicate issue", type="string", required=True)
        declared = self.graph(
            inputs={**literal_inputs, "issue_id": InputBinding(key="duplicate_issue")},
            parameters=(parameter,),
        )
        validate_close_duplicate_node(declared, declared.node("close"))
        integer = self.graph(
            inputs={**literal_inputs, "issue_id": InputBinding(key="duplicate_issue")},
            parameters=(GraphParameter(key="duplicate_issue", label="Duplicate issue", type="integer", required=True),),
        )
        with self.assertRaisesRegex(ValueError, "root string launch parameters"):
            validate_close_duplicate_node(integer, integer.node("close"))
        project_node = SimpleNamespace(inputs={
            **literal_inputs, "project": ReferenceBinding(node_id="other", field="project"),
        })
        with self.assertRaisesRegex(ValueError, "Duplicate closure"):
            validate_close_duplicate_node(definition, project_node)

    async def test_dispatch_rejects_automation_child_and_unadmitted_parameter_bindings(self):
        parameter = GraphParameter(key="duplicate_issue", label="Duplicate issue", type="string", required=True)
        definition = self.graph(
            inputs={
                "issue_id": InputBinding(key="duplicate_issue"),
                "canonical_issue_id": LiteralBinding(value=CANONICAL),
                "original_session_id": LiteralBinding(value=ORIGINAL),
            },
            parameters=(parameter,),
        )
        node = definition.node("close")
        args = {"issue_id": ISSUE, "canonical_issue_id": CANONICAL, "original_session_id": ORIGINAL}
        from taskonaut.agent_graph_instance import LaunchInputs, record_inputs

        await self.admit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            record_inputs(self.database, db, turn, LaunchInputs(parameters={"duplicate_issue": ISSUE}),
                          start_instance=False)
        async with self.database.sessions() as db:
            await check_close_duplicate_dispatch(
                self.database, db, self.scope, definition, node, args,
            )
        with self.assertRaisesRegex(PermissionError, "root string launch parameters"):
            async with self.database.sessions() as db:
                await check_close_duplicate_dispatch(
                    self.database, db, replace(self.scope, surface="automation"), definition, node, args,
                )
        async with self.database.sessions() as db:
            with self.assertRaisesRegex(PermissionError, "root string launch parameters"):
                await check_close_duplicate_dispatch(
                    self.database, db,
                    replace(self.scope, graph=self.scope.graph.model_copy(
                        update={"invocation_id": "child"},
                    )),
                    definition, node, args,
                )
        async with self.database.sessions() as db:
            with self.assertRaisesRegex(PermissionError, "root string launch parameters"):
                await check_close_duplicate_dispatch(
                    self.database, db, self.scope, definition, node,
                    {**args, "issue_id": CANONICAL_ID},
                )

    async def test_root_string_launch_parameter_is_accepted(self):
        await self.write_receipts()
        definition = self.graph(
            inputs={
                "issue_id": InputBinding(key="duplicate_issue"),
                "canonical_issue_id": LiteralBinding(value=CANONICAL),
                "original_session_id": LiteralBinding(value=ORIGINAL),
            },
            parameters=(
                GraphParameter(key="duplicate_issue", label="Duplicate issue", type="string", required=True),
            ),
        )
        await self.admit(definition)
        from taskonaut.agent_graph_instance import LaunchInputs, record_inputs

        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            record_inputs(self.database, db, turn, LaunchInputs(parameters={"duplicate_issue": ISSUE}),
                          start_instance=False)
        args = {"issue_id": ISSUE, "canonical_issue_id": CANONICAL, "original_session_id": ORIGINAL}
        host = HostInvocation(
            self.scope.root_run_id, "visit_1", "turn",
            scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_close_duplicate"),
            args,
        )
        with (
            patch("taskonaut.runtime.current",
                  return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request),
        ):
            result = await self.service.execution.tool(
                self.scope, self.grant, "youtrack_issue_close_duplicate", args,
                host_invocation=host,
            )
        self.assertEqual(result["state"], "Closed")

    async def test_refuses_creation_not_in_the_exact_private_session(self):
        evidence = self.receipts["creation"][3]
        evidence.binding.scope = replace(evidence.binding.scope, session_id="other")
        await self.assert_refused("one confirmed same-session creation receipt")

    async def test_refuses_creation_that_only_reused_an_existing_issue(self):
        evidence = self.receipts["creation"][3]
        evidence.host_result["value"]["created"] = False
        await self.assert_refused("one confirmed same-session creation receipt")

    async def test_refuses_original_session_that_is_not_private(self):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, ORIGINAL)
            session.visibility = "shared"
        await self.assert_refused("exact original private session")

    async def test_refuses_closure_from_another_session(self):
        await self.write_receipts()
        args = {
            "issue_id": ISSUE,
            "canonical_issue_id": CANONICAL,
            "original_session_id": ORIGINAL,
        }
        other = replace(self.scope, session_id="session")
        with self.assertRaisesRegex(PermissionError, "exact original private session"):
            await self.service.execution._confirmed_tracker_issue(
                other, self.grant, args, action="youtrack_issue_close_duplicate",
            )
        self.assertEqual(self.provider_calls, [])

    async def test_refuses_missing_release_receipt(self):
        self.receipts.pop("release")
        await self.assert_refused("confirmed release receipt")

    async def test_refuses_unresolved_write_in_the_original_session(self):
        await self.write_receipts()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="unresolved", session_id=ORIGINAL, turn_id="original-turn-2", actor_id="actor",
                tool_name=scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_update"),
                arguments=self.database.security.seal("{}"), fingerprint="u" * 64,
                state="failed", settled_at=None, resolution=None,
            ))
        await self.admit()
        with (
            patch("taskonaut.runtime.current",
                  return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request),
            self.assertRaisesRegex(PermissionError, "unresolved write"),
        ):
            await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertNotIn(("POST", f"/api/issues/{ISSUE}/comments"), self.provider_calls)

    async def test_refuses_a_canonical_issue_in_another_project(self):
        self.canonical_state = {
            "id": CANONICAL_ID, "idReadable": CANONICAL, "project": {"id": "0-2"},
        }
        await self.assert_provider_refusal("not a distinct issue in the authorized project")

    async def test_refuses_the_duplicate_as_its_own_canonical_issue(self):
        self.canonical_state = {
            "id": ISSUE, "idReadable": READABLE, "project": {"id": PROJECT},
        }
        await self.assert_provider_refusal("not a distinct issue in the authorized project")

    async def test_refuses_not_open_or_newer_holder(self):
        self.issue_state["customFields"] = [
            {**field, "value": {"name": "Review"} if field["name"] == "State" else field["value"]}
            for field in self.issue_state["customFields"]
        ]
        await self.assert_provider_refusal("not in the required state")

    async def test_refuses_a_newer_holder(self):
        self.issue_state["customFields"] = [
            {**field, "value": "newer" if field["name"] == "Agent Session" else field["value"]}
            for field in self.issue_state["customFields"]
        ]
        await self.assert_provider_refusal("has another holder")

    async def test_refuses_a_newer_claim_or_intervening_comment(self):
        self.comments.append({
            "id": "7-26", "text": "Intervening comment", "created": 55,
            "updated": None, "deleted": False,
        })
        await self.assert_provider_refusal("intervening comments")

    async def test_refuses_a_claim_comment_without_deleted_false(self):
        self.comments[0]["deleted"] = None
        await self.assert_provider_refusal("claim receipt is no longer current")

    async def test_refuses_a_release_comment_without_deleted_false(self):
        self.comments[1]["deleted"] = True
        await self.assert_provider_refusal("release receipt is no longer current")

    async def test_rechecks_full_journal_immediately_before_mutation(self):
        self.inject_intervening_comment = True
        await self.assert_provider_refusal("intervening comments")

    async def test_refuses_a_comment_at_the_release_millisecond(self):
        self.comments.append({
            "id": "7-28", "text": "Equal-time comment", "created": RELEASE_CREATED,
            "updated": None, "deleted": False,
        })
        await self.assert_provider_refusal("intervening comments")

    async def test_refuses_activity_from_previously_excluded_tags_category(self):
        self.extra_tag_activity = True
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_requires_revision_advance_before_the_final_stamp(self):
        self.transition_advances_revision = False
        await self.assert_no_stamp_refusal("revision did not advance after the closure transition")

    async def test_refuses_intervening_activity_before_the_final_stamp(self):
        self.extra_post_transition_activity = True
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_refuses_unprovable_post_transition_revision_before_the_final_stamp(self):
        self.record_transition_activity = False
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_refuses_provider_updated_after_transition_activity_timestamp(self):
        self.transition_updated_timestamp = 62
        await self.assert_no_stamp_refusal("does not match the closure transition")

    async def test_refuses_transition_activity_not_after_closure_comment(self):
        self.transition_activity_timestamp = 60
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_refuses_malformed_issue_resolved_companion_before_the_final_stamp(self):
        self.companion_field_id = "created"
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_refuses_mismatched_issue_resolved_companion_timestamp_before_the_final_stamp(self):
        self.companion_timestamp_delta = 1
        await self.assert_no_stamp_refusal("intervening activity or is ambiguous")

    async def test_refuses_revision_newer_than_the_confirmed_release(self):
        self.issue_state["updated"] = RELEASE_CREATED + 1
        await self.assert_provider_refusal("revision newer than the confirmed release")

    async def test_refuses_a_cleared_holder(self):
        self.issue_state["customFields"] = [
            {**field, "value": None if field["name"] == "Agent Session" else field["value"]}
            for field in self.issue_state["customFields"]
        ]
        await self.assert_provider_refusal("has another holder")

    async def test_refuses_a_newer_claim_by_another_holder(self):
        self.comments.append({
            "id": "7-26",
            "text": "## Взял\n\n- **Кто:** taskonaut, сессия `newer`, `qa-taskonaut`",
            "created": 55, "updated": None, "deleted": False,
        })
        await self.assert_provider_refusal("claim receipt is no longer current")

    async def test_uncertain_dispatch_is_preserved_and_not_repeated(self):
        self.fail_comment_post = True
        await self.write_receipts()
        await self.admit()
        with (
            patch("taskonaut.runtime.current",
                  return_value=SimpleNamespace(product_connections=self.service)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=self.request),
        ):
            with self.assertRaises(RuntimeError):
                await self.database.graphs.execute_deterministic(self.scope, "turn")
            name = scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_close_duplicate")
            async with self.database.sessions() as db:
                row = (await db.scalars(select(Effect).where(Effect.tool_name == name))).one()
            self.assertEqual(row.state, "pending")
            evidence = json.loads(self.database.security.unseal(row.resolution))
            self.assertEqual(evidence["phase"], "dispatch_claimed")
            self.assertEqual(evidence["dispatch"]["path"], f"/api/issues/{ISSUE}/comments")
            with self.assertRaises((PermissionError, ToolFailed, RuntimeError)):
                await self.database.graphs.recover_deterministic(self.scope, "turn")
            with self.assertRaises((PermissionError, ToolFailed, RuntimeError)):
                await self.database.graphs.execute_deterministic(self.scope, "turn")
            fresh = replace(self.scope, turn_id="fresh", graph=None)
            args = {
                "issue_id": ISSUE,
                "canonical_issue_id": CANONICAL,
                "original_session_id": ORIGINAL,
            }
            with self.assertRaisesRegex(PermissionError, "unresolved write"):
                await self.service.execution._confirmed_tracker_issue(
                    fresh, self.grant, args, action="youtrack_issue_close_duplicate",
                )
        self.assertEqual(self.provider_calls.count(("POST", f"/api/issues/{ISSUE}/comments")), 1)


@unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
class DuplicateReadbackRetryTests(DuplicateCloseFixture):
    def _effect(self, *, authorize=None):
        return SimpleNamespace(
            binding=SimpleNamespace(scope=self.scope, operation="youtrack_issue_close_duplicate"),
            database=self.database, loop=asyncio.get_running_loop(),
            authorize=authorize or AsyncMock(), claim=AsyncMock(), prepare=AsyncMock(),
            acknowledge=AsyncMock(), observe=AsyncMock(),
        )

    def _target(self):
        return {
            "issue_id": ISSUE,
            "id_readable": READABLE,
            "project": {"id": PROJECT},
            "canonical_issue_id": CANONICAL,
            "original_session_id": ORIGINAL,
            "original_host": HOST,
            "claim_comment_id": CLAIM_COMMENT,
            "release_comment_id": RELEASE_COMMENT,
            "created_summary": "Duplicate",
            "created_description": "Body",
        }

    def _credentials(self):
        return {
            "base_url": "https://youtrack.example.test", "token": secrets.token_urlsafe(32),
            "project_ids": [PROJECT], "write": True, "kind": "personal",
        }

    async def _run_direct(self, request, effect):
        from taskonaut.integrations.youtrack_duplicate import run_duplicate_close_operation

        with (
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
            patch("taskonaut.integrations.youtrack_duplicate.time.sleep") as sleep,
        ):
            try:
                result = await run_duplicate_close_operation(
                    effect, self._target(), self._credentials(), shared_account=False,
                )
            except (ConnectorError, PermissionError) as error:
                return None, error, sleep
        return result, None, sleep

    async def test_post_write_transient_get_readback_retries_without_repeating_writes(self):
        from agent_workspace.youtrack.transport import TrackerError

        attempted = []
        failures = [
            TrackerError(f"GET /api/issues/{ISSUE}/comments/{CLOSE_COMMENT}: HTTP 503", http_status=503),
            TimeoutError("read-back timed out"),
        ]
        readback = f"/api/issues/{ISSUE}/comments/{CLOSE_COMMENT}"

        def request(method, url, params, body):
            attempted.append((method, url))
            if method == "GET" and url == readback and failures:
                raise failures.pop(0)
            return self.request(method, url, params, body)

        effect = self._effect()
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(error)
        self.assertEqual(result["state"], "Closed")
        self.assertEqual(result["comment_id"], CLOSE_COMMENT)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.5])
        self.assertEqual(effect.authorize.await_count, len(attempted))
        self.assertEqual(self.provider_calls.count(("POST", f"/api/issues/{ISSUE}/comments")), 1)
        self.assertEqual(self.provider_calls.count(("POST", "/api/commands")), 1)
        self.assertEqual(self.provider_calls.count(("POST", f"/api/issues/{ISSUE}")), 1)

    async def test_post_write_error_is_never_retried(self):
        from agent_workspace.youtrack.transport import TrackerError

        writes = []

        def request(method, url, params, body):
            if method == "POST" and url == f"/api/issues/{ISSUE}/comments":
                writes.append((method, url))
                raise TrackerError(f"POST {url}: HTTP 503", http_status=503)
            return self.request(method, url, params, body)

        effect = self._effect()
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertEqual(writes, [("POST", f"/api/issues/{ISSUE}/comments")])
        self.assertEqual(effect.claim.await_count, 1)
        sleep.assert_not_called()
        self.assertEqual(
            (error.dispatched, error.status_code, error.transient_category),
            (True, 503, "server_error"),
        )

    async def test_post_write_non_transient_get_fails_immediately_without_retry(self):
        from agent_workspace.youtrack.transport import TrackerError

        readback = f"/api/issues/{ISSUE}/comments/{CLOSE_COMMENT}"
        gets_after_write = 0

        def request(method, url, params, body):
            nonlocal gets_after_write
            if method == "GET" and url == readback:
                gets_after_write += 1
                raise TrackerError(f"GET {url}: HTTP 404", http_status=404)
            return self.request(method, url, params, body)

        effect = self._effect()
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertEqual(gets_after_write, 1)
        sleep.assert_not_called()
        self.assertEqual(
            (error.dispatched, error.status_code, error.transient_category),
            (True, 404, None),
        )

    async def test_authorize_revocation_between_get_attempts_fails_closed(self):
        from agent_workspace.youtrack.transport import TrackerError

        readback = f"/api/issues/{ISSUE}/comments/{CLOSE_COMMENT}"
        state = {"failed": False, "gets_after_write": 0}

        async def authorize():
            if state["failed"]:
                raise PermissionError("The requester authority changed.")

        def request(method, url, params, body):
            if method == "GET" and url == readback:
                state["gets_after_write"] += 1
                state["failed"] = True
                raise TrackerError(f"GET {url}: HTTP 503", http_status=503)
            return self.request(method, url, params, body)

        effect = self._effect(authorize=authorize)
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(result)
        self.assertIsInstance(error, PermissionError)
        self.assertEqual(state["gets_after_write"], 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5])

    async def test_pre_dispatch_get_failure_preserves_not_dispatched_and_metadata(self):
        from agent_workspace.youtrack.transport import TrackerError

        for error, expected in (
            (
                TrackerError(f"GET /api/issues/{ISSUE}/comments: HTTP 503", http_status=503),
                (False, 503, None, "server_error"),
            ),
            (
                TrackerError(f"GET /api/issues/{ISSUE}/comments: deadline exceeded"),
                (False, None, None, "timeout"),
            ),
            (
                TrackerError(f"GET /api/issues/{ISSUE}/comments: transport failed"),
                (False, None, None, "network"),
            ),
        ):
            with self.subTest(expected=expected):
                calls = []

                def request(method, url, params, body, err=error, log=calls):
                    log.append((method, url))
                    raise err

                effect = self._effect()
                result, caught, sleep = await self._run_direct(request, effect)
                self.assertIsNone(result)
                self.assertIsInstance(caught, ConnectorError)
                self.assertEqual(calls, [("GET", f"/api/issues/{ISSUE}/comments")])
                sleep.assert_not_called()
                self.assertEqual(
                    (caught.dispatched, caught.status_code,
                     caught.retry_after, caught.transient_category),
                    expected,
                )

    async def test_post_write_get_exhaustion_is_bounded_and_fails_closed(self):
        from agent_workspace.youtrack.transport import TrackerError

        readback = f"/api/issues/{ISSUE}/comments/{CLOSE_COMMENT}"
        gets_after_write = 0

        def request(method, url, params, body):
            nonlocal gets_after_write
            if method == "GET" and url == readback:
                gets_after_write += 1
                raise TrackerError(f"GET {url}: HTTP 503", http_status=503)
            return self.request(method, url, params, body)

        effect = self._effect()
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertEqual(gets_after_write, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.5])
        self.assertEqual(self.provider_calls.count(("POST", f"/api/issues/{ISSUE}/comments")), 1)
        self.assertEqual(self.provider_calls.count(("POST", "/api/commands")), 1)
        self.assertEqual(self.provider_calls.count(("POST", f"/api/issues/{ISSUE}")), 1)
        self.assertEqual(
            (error.dispatched, error.status_code, error.retry_after, error.transient_category),
            (True, 503, None, "server_error"),
        )

    async def test_post_write_retry_after_beyond_sleep_cap_is_not_retried(self):
        from agent_workspace.youtrack.transport import TrackerError

        readback = f"/api/issues/{ISSUE}/comments/{CLOSE_COMMENT}"
        gets_after_write = 0

        def request(method, url, params, body):
            nonlocal gets_after_write
            if method == "GET" and url == readback:
                gets_after_write += 1
                error = TrackerError(f"GET {url}: HTTP 429", http_status=429)
                error.retry_after = 10
                raise error
            return self.request(method, url, params, body)

        effect = self._effect()
        result, error, sleep = await self._run_direct(request, effect)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertEqual(gets_after_write, 1)
        sleep.assert_not_called()
        self.assertEqual(
            (error.dispatched, error.status_code, error.retry_after, error.transient_category),
            (True, 429, 10, "rate_limit"),
        )


if __name__ == "__main__":
    unittest.main()
