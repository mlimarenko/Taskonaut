"""A deterministic graph host read is readable through the existing action endpoint."""

import hashlib
import json
import secrets
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_URL, uuid5

import httpx
import test_gitlab_account_authority as fixtures
from app.connection_authority import authority
from app.connector_errors import ConnectorError
from connection_instances import catalog_grants, connect, revoke, seed_instance
from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.step_persistence import StepEvent
from sqlalchemy import select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    DeterministicNode,
    LiteralBinding,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.artifacts import SOURCE_CAPTURE_PREFIX, retained_artifact
from taskonaut.contracts import Grant, PreparedTurn
from taskonaut.delegation_models import DelegatedSession, DelegatedTurn
from taskonaut.models import Artifact, ProductTurnAuthority, Session, Turn, User
from taskonaut.product_identity import ProductGrant
from taskonaut.source_captures import SourceCaptures, encoded
from taskonaut.storage import ObjectStore
from taskonaut.work_progress import WorkProgress

TOKEN = "synthetic-sonarqube-read-token"


def component():
    return {"component": {
        "key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK",
        "measures": [{"metric": "alert_status", "value": "OK"},
                     {"metric": "bugs", "value": "3"}],
    }}


class DeterministicCaptureActionTests(fixtures.AccountAuthorityFixture):
    def save_instance(self, instance_id, credentials, label):
        from connection_instances import connect

        connect(self.store, self.service.security, instance_id, credentials, label)

    async def prepare(self, *, product=False, with_gitlab=False, failure=None):
        """Dispatch one deterministic SonarQube read and retain its capture."""
        self.sonar_instance = self.service.connectors.create_instance("sonarqube", "SonarQube")["instance_id"]
        self.save_instance(
            self.sonar_instance,
            {"base_url": "https://sonar.example.test", "token": TOKEN,
             "account_scope": "full", "write": False},
            "SonarQube",
        )
        catalog = await self.service.catalog("actor")
        selections = [row["id"] for row in catalog if row["instance_id"] == self.sonar_instance]
        if with_gitlab:
            selections.append(self.grant.id)
        grants = await self.service.resolve_grants("actor", selections)
        grant, = (item for item in grants if item.kind == "sonarqube")
        scope = replace(self.scope, grants=grants)
        product_grant = None
        if product:
            def version(auth_version):
                return hashlib.sha256(f"actor:{auth_version}".encode()).hexdigest()

            async def authorize(db, saved):
                user = await db.get(User, "actor")
                if saved != ProductGrant("actor", version(user.auth_version)):
                    raise HTTPException(403, "Original authority changed.")

            product_grant = ProductGrant("actor", version(self.user.auth_version))
            self.database.product_identity = SimpleNamespace(authorize_admission=AsyncMock(side_effect=authorize))
            scope = replace(scope, product_grant=product_grant)

        self.database.settings.artifact_bucket = ""
        self.database.settings.artifact_endpoint = ""
        objects = ObjectStore(self.database.settings, self.database.security)
        self.service.source_captures = SourceCaptures(self.database, objects, self.service)

        node = DeterministicNode(
            id="verify", label="Read SonarQube", operation="sonarqube_project_status",
            grant_id=grant.id,
            inputs={"project_key": LiteralBinding(value="taskonaut")},
            outputs=("project", "source"), outcomes=("success", "read_refused"), error_outcome="read_refused",
        )
        definition = AgentGraphDefinition(
            id="sonar-read", name="SonarQube read", entry_node_id="verify",
            nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="verify", on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("Synthetic SonarQube read")
            turn.connections = json.dumps([item.id for item in grants])
            if product_grant:
                db.add(ProductTurnAuthority(turn_id="turn", actor_id="actor",
                                            authority_version=product_grant.authority_version))
            (await db.get(Session, "session")).workspace_scope = scope.workspace_key
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="verify", visit=1, transitions=0,
                                 state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="verify",
                                   started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        scope = replace(scope, graph=binding)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=scope, prompt="")))

        def respond(request):
            self.assertEqual(request.url.host, "sonar.example.test")
            self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
            if failure is not None:
                raise failure
            if request.url.path == "/api/qualitygates/project_status":
                self.assertEqual(request.url.params["projectKey"], "taskonaut")
                return httpx.Response(200, json={"projectStatus": {"status": "OK", "conditions": []}})
            self.assertEqual(request.url.path, "/api/measures/component")
            self.assertEqual(request.url.params["component"], "taskonaut")
            return httpx.Response(200, json=component())

        with patch(
            "app.integrations.sonarqube.httpx.AsyncClient",
            side_effect=lambda **kw: self.original_client(
                transport=httpx.MockTransport(respond), **kw),
        ), patch("taskonaut.runtime.current",
                 return_value=SimpleNamespace(product_connections=self.service)):
            output = await graphs.execute_deterministic(scope, "turn")
        if failure is not None:
            return output
        self.assertEqual(output.outcome, "success")

        async with self.database.sessions() as db:
            self.capture = (await db.scalars(select(Artifact).where(
                Artifact.name.startswith(SOURCE_CAPTURE_PREFIX)))).one()
            self.turn = await db.get(Turn, "turn")
            self.reader = await db.get(User, "actor")
        async with self.database.sessions.begin() as db:
            db.add(User(id="intruder", username="intruder", display_name="Intruder",
                        password="unused", role="member"))
        async with self.database.sessions() as db:
            self.intruder = await db.get(User, "intruder")

    def runtime(self):
        async def list_events(*, run_id):
            return []

        async def latest_snapshot(*, run_id, include_interrupted=False):
            return None

        return SimpleNamespace(
            database=self.database, security=self.database.security,
            settings=self.database.settings, product_connections=self.service,
            stores=SimpleNamespace(steps=SimpleNamespace(
                list_events=list_events, latest_snapshot=latest_snapshot)),
        )

    async def action(self, action_id, *, reader=None, capture_id=None, **kwargs):
        return await WorkProgress(self.runtime()).action(
            self.turn, action_id, None, reader=reader or self.reader,
            capture_id=capture_id, **kwargs,
        )

    async def test_native_read_retains_known_reason_without_the_provider_message(self):
        private_detail = f"synthetic provider body {TOKEN}"
        result = await self.prepare(failure=ConnectorError(private_detail, code="source_changed"))
        self.assertEqual((result.outcome, result.error), ("read_refused", "Operation failed."))
        self.assertEqual(result.data, {"failure_reason": "source_changed"})
        self.assertNotIn(private_detail, result.model_dump_json())
        async with self.database.sessions() as db:
            captures = await db.scalars(select(Artifact).where(Artifact.name.startswith(SOURCE_CAPTURE_PREFIX)))
            self.assertEqual(captures.all(), [])

    async def test_native_read_does_not_expose_a_reason_for_another_operation(self):
        result = await self.prepare(failure=ConnectorError(TOKEN, code="article_lines_unavailable"))
        self.assertEqual((result.outcome, result.error, result.data), ("read_refused", "Operation failed.", {}))
        self.assertNotIn(TOKEN, result.model_dump_json())

    async def test_deterministic_host_read_is_served_from_its_retained_capture(self):
        await self.prepare()
        result, source_session = await self.action("visit_1", capture_id=self.capture.id)
        self.assertEqual(source_session, "session")
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["source_turn_id"], result["source_step_ordinal"]), ("turn", 1))
        self.assertEqual(result["content_scope"], "original_source_capture")
        self.assertEqual(result["source_capture"]["id"], self.capture.id)
        self.assertEqual(result["source_capture"]["operation"], "sonarqube_project_status")
        self.assertIn("taskonaut", result["input"])
        self.assertEqual(json.loads(result["output"])["project"]["key"], "taskonaut")
        self.assertNotIn(TOKEN, result["input"])
        self.assertNotIn(TOKEN, result["output"])
        self.assertEqual(result["output_window"]["state"], "complete")
        self.assertEqual(len(result["revision"]), 64)

        windowed, _ = await self.action(
            "visit_1", capture_id=self.capture.id, output_offset=0, limit=10,
            revision=result["revision"])
        self.assertEqual(windowed["output_window"]["state"], "partial")
        self.assertEqual(windowed["output_window"]["next_offset"], 10)
        self.assertEqual(len(windowed["output"]), 10)

        with self.assertRaises(HTTPException) as error:
            await self.action("visit_1", capture_id=self.capture.id, output_offset=0,
                              limit=10, revision="0" * 64)
        self.assertEqual(error.exception.status_code, 409)

    async def test_foreign_and_unknown_captures_stay_refused(self):
        await self.prepare()
        with self.assertRaises(HTTPException) as error:
            await self.action("visit_2", capture_id=self.capture.id)
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            await self.action("visit_1", capture_id="00000000-0000-0000-0000-000000000000")
        self.assertEqual(error.exception.status_code, 404)

        with self.assertRaises(HTTPException) as error:
            await self.action("visit_1", reader=self.intruder, capture_id=self.capture.id)
        self.assertEqual(error.exception.status_code, 403)

    async def test_saved_call_is_listed_only_while_its_capture_exists(self):
        await self.prepare()
        listed = await self.service.source_captures.available(self.turn, ["visit_1", "visit_2"])
        self.assertEqual(set(listed), {"visit_1"})

        async with self.database.sessions() as db:
            calls = await self.database.graphs.saved_host_calls(db, "turn")
        self.assertEqual([call.action_id for call in calls], ["visit_1"])
        self.assertTrue(calls[0].name.startswith("sonarqube_"))
        self.assertTrue(calls[0].name.endswith("_project_status"))
        self.assertEqual(await WorkProgress(self.runtime())._saved_actions(self.turn, [], self.reader), [])

    async def test_listing_requires_original_product_epoch_and_live_connector(self):
        await self.prepare(product=True)
        progress = WorkProgress(self.runtime())
        with patch.object(self.service.source_captures.objects, "get", new_callable=AsyncMock) as objects:
            listed = await progress._saved_actions(self.turn, [], self.reader)
            self.assertEqual([item["id"] for item in listed], ["visit_1"])
            async with self.database.sessions.begin() as db:
                (await db.get(Session, "session")).visibility = "shared"
            async with self.database.sessions() as db:
                await self.database.execution_session(db, "session", self.intruder)
            self.assertEqual(await progress._saved_actions(self.turn, [], self.intruder), [])
            objects.assert_not_awaited()
            async with self.database.sessions.begin() as db:
                (await db.get(User, "actor")).auth_version += 1
            async with self.database.sessions() as db:
                changed_reader = await db.get(User, "actor")
            self.assertEqual(await progress._saved_actions(self.turn, [], changed_reader), [])

    async def test_candidate_lookup_checks_past_first_256(self):
        await self.prepare()
        candidates = [f"wait_1_{attempt}" for attempt in range(1, 257)] + ["visit_1"]
        found = await self.service.source_captures.available(self.turn, candidates)
        self.assertEqual(set(found), {"visit_1"})

    async def test_child_capture_uses_child_call_key_and_parent_budget(self):
        await self.prepare()
        captures = self.service.source_captures
        async with self.database.sessions.begin() as db:
            db.add(Session(id="child-session", owner_id="actor", model="test", visibility="private",
                           status="completed"))
            await db.flush()
            db.add(Turn(id="child", session_id="child-session", actor_id="actor", model="test",
                        status="completed", request_key="child", request_fingerprint="child",
                        prompt="test", workflow_id="child"))
            await db.flush()
            db.add(DelegatedSession(session_id="child-session", parent_session_id="session",
                                    parent_turn_id="turn", initial_turn_id="child", actor_id="actor",
                                    tool_call_id="delegate", fingerprint="f", grants="[]",
                                    depth=1, name="child", avatar=0))
            await db.flush()
            db.add(DelegatedTurn(turn_id="child", session_id="child-session"))
            db.add(Artifact(session_id="session", turn_id="turn",
                            name=SOURCE_CAPTURE_PREFIX + captures.action_key("child", "child:visit:2", "visit_2"),
                            digest="d" * 64, content_hash="c" * 64, media_type="application/json", size=1))
        async with self.database.sessions() as db:
            child = await db.get(Turn, "child")
        self.assertEqual(set(await captures.available(child, ["visit_1", "visit_2"])), {"visit_2"})
        self.assertEqual(set(await captures.available(self.turn, ["visit_1", "visit_2"])), {"visit_1"})

    async def test_reconnected_connector_withholds_listing(self):
        await self.prepare(product=True)
        progress = WorkProgress(self.runtime())
        self.assertEqual(len(await progress._saved_actions(self.turn, [], self.reader)), 1)
        self.save_instance(
            self.sonar_instance, {"base_url": "https://sonar.example.test", "token": "replacement-token",
                          "account_scope": "full", "write": False}, "SonarQube",
        )
        self.assertEqual(await progress._saved_actions(self.turn, [], self.reader), [])

    async def test_listing_and_detail_require_the_same_admitted_connections(self):
        await self.prepare(product=True, with_gitlab=True)
        progress = WorkProgress(self.runtime())
        self.assertEqual([item["id"] for item in await progress._saved_actions(self.turn, [], self.reader)],
                         ["visit_1"])
        self.save_instance(self.gitlab, {**self.saved, "token": secrets.token_urlsafe(32)}, "GitLab")
        self.assertEqual(await progress._saved_actions(self.turn, [], self.reader), [])
        with self.assertRaises(HTTPException) as denied:
            await self.action("visit_1")
        self.assertEqual(denied.exception.status_code, 403)


PIPING = "10000000-0000-4000-8000-000000000005"
PIPING_TOKEN = "retired-inventory-token-0123456789abcdef"
CAPTURE_CALL = "call-1"
ROTATED_TOKEN = "rotated-inventory-token-0123456789abcdef"
T0 = datetime(2026, 10, 30, 19, 22, tzinfo=UTC)


class RetiredInventorySnapshotTests(fixtures.AccountAuthorityFixture):
    """Pre-cutover Piping inventory history keeps its original authority fence."""

    def historical_grant(self, instance_id):
        """Recompute the exact ed4ecb1 preimage for one unchanged instance."""
        row = self.store.rows("SELECT * FROM connections WHERE instance_id=?", (instance_id,))[0]
        saved = json.loads(self.service.security.decrypt(row["encrypted"]))
        policy = self.service.connectors.policy(instance_id)
        revision = self.store.rows(
            "SELECT MAX(id) AS revision FROM connection_audit WHERE instance_id=?", (instance_id,),
        )[0]["revision"]
        reference = {
            "provider": "piping", "personal_owner": None, "repository_id": None,
            "access": "organization", "policy_audit": revision,
            "epoch": authority(saved, row["encrypted"]),
            "read_only": True,
            "excluded_tools": list(policy["excluded_tools"]),
            "account_scope": "full", "base_url": saved["base_url"],
        }
        digest = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
        return Grant(
            id=str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + digest)),
            kind="piping", revision=int(digest[:7], 16) + 1, credential="", read_only=True,
            policy={"require_approval": False, "excluded_tools": list(policy["excluded_tools"]),
                    "product": {"provider": "piping", "personal_owner": None,
                                "access": "organization", "repository_id": None,
                                "authority": digest, "account_scope": "full",
                                "base_url": saved["base_url"]}},
        )

    def host_name(self):
        return f"piping_{self.piping_grant.id[:8]}_get_device"

    async def prepare(self, *, captured):
        self.piping_instance = seed_instance(self.store, "piping", PIPING, "Piping MCP")
        connect(self.store, self.service.security, self.piping_instance, {
            "base_url": "https://piping.example.test/api/v1/mcp",
            "token": PIPING_TOKEN, "account_scope": "full", "kind": "personal",
        }, "Piping MCP", read_only=True)
        self.piping_grant = self.historical_grant(self.piping_instance)
        self.assertEqual(await catalog_grants(self.service, "actor", self.piping_instance), [])
        with self.assertRaises(HTTPException):
            await self.service.resolve_grants("actor", [self.piping_grant.id])
        scope = replace(self.scope, grants=[self.piping_grant])
        self.database.settings.artifact_bucket = ""
        self.database.settings.artifact_endpoint = ""
        objects = ObjectStore(self.database.settings, self.database.security)
        self.captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = self.captures
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.connections = json.dumps([self.piping_grant.id])
            (await db.get(Session, "session")).workspace_scope = scope.workspace_key
            turn.preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=scope, prompt="")))
        async with self.database.sessions.begin() as db:
            db.add(User(id="intruder", username="intruder", display_name="Intruder",
                        password="unused", role="member"))
        async with self.database.sessions() as db:
            self.turn = await db.get(Turn, "turn")
            self.reader = await db.get(User, "actor")
            self.intruder = await db.get(User, "intruder")
        if captured:
            await self.store_capture(objects)

    async def store_capture(self, objects):
        """Persist the exact envelope a retired Piping read retained before removal."""
        name = SOURCE_CAPTURE_PREFIX + self.captures.action_key("turn", "turn", CAPTURE_CALL)
        output = json.dumps(
            {"data": {"id": "device", "name": "core-sw-1", "echo": PIPING_TOKEN}},
            separators=(",", ":"),
        )
        envelope = {
            "format": "taskonaut-source-capture", "turn_id": "turn", "session_id": "session",
            "run_id": "turn", "call_id": CAPTURE_CALL, "input_id": "input",
            "operation": "piping_get_device", "invocation_started_at": None,
            "invocation_finished_at": None, "kind": "read",
            "authority": {
                "grant_id": self.piping_grant.id,
                "grant_revision": self.piping_grant.revision,
                "policy": self.piping_grant.policy, "actor_id": "actor",
                "auth_version": self.reader.auth_version, "product_grant": None,
            },
            "selected_scope": self.piping_grant.policy["product"],
            "description": {
                "observed_scope": {"id": "device", "sourceUri": "piping://device"},
                "source_revision": None, "source_coordinates": {},
                "readability": "readable", "source_completeness": "unknown",
            },
            "input": json.dumps({"device_id": "device"}, separators=(",", ":")),
            "output": output, "original_output_chars": len(output), "retention": "complete",
        }
        observation = self.database.security.object_id(encoded({
            key: value for key, value in envelope.items()
            if key not in {"invocation_started_at", "invocation_finished_at"}
        }))
        envelope["observation"] = observation
        content = encoded(envelope)
        digest = await objects.put(content)
        row = retained_artifact(
            artifact_id=self.captures.artifact_id(name, observation),
            session_id="session", turn_id="turn", name=name, digest=digest, content=content,
        )
        async with self.database.sessions.begin() as db:
            db.add(row)

    def runtime(self):
        retained = SimpleNamespace(messages=[
            ModelResponse(parts=[ToolCallPart(
                self.host_name(), {"device_id": "device"}, tool_call_id=CAPTURE_CALL)], run_id="turn"),
            ModelRequest(parts=[ToolReturnPart(
                self.host_name(),
                {"data": {"id": "device", "name": "operator-only", "echo": PIPING_TOKEN}},
                tool_call_id=CAPTURE_CALL)]),
        ])

        async def latest_snapshot(**_kwargs):
            return retained

        return SimpleNamespace(
            database=self.database, security=self.database.security,
            settings=self.database.settings, product_connections=self.service,
            stores=SimpleNamespace(steps=SimpleNamespace(latest_snapshot=latest_snapshot)),
        )

    async def observe(self, reader):
        async def events(_self, _turn_id):
            name = self.host_name()
            return [
                StepEvent(run_id="turn", kind="tool_call_started", step_index=1,
                          tool_call_id=CAPTURE_CALL, tool_name=name, timestamp=T0),
                StepEvent(run_id="turn", kind="tool_call_completed", step_index=1,
                          tool_call_id=CAPTURE_CALL, tool_name=name, timestamp=T0),
            ]

        with patch.object(WorkProgress, "_events", events):
            return await WorkProgress(self.runtime()).action(
                self.turn, CAPTURE_CALL, None, reader=reader)

    def rotate(self):
        connect(self.store, self.service.security, self.piping_instance, {
            "base_url": "https://piping.example.test/api/v1/mcp",
            "token": ROTATED_TOKEN, "account_scope": "full", "kind": "personal",
        }, "Piping MCP", read_only=True)

    def revoke(self):
        revoke(self.store, self.piping_instance)

    async def test_historical_captured_inventory_read_is_available_to_its_original_requester(self):
        await self.prepare(captured=True)
        result, _ = await self.observe(self.reader)
        self.assertEqual(result["content_scope"], "original_source_capture")
        self.assertEqual(result["source_capture"]["operation"], "piping_get_device")
        self.assertIn("core-sw-1", result["output"])
        self.assertNotIn(PIPING_TOKEN, result["input"] + result["output"])
        with self.assertRaises(HTTPException) as foreign:
            await self.observe(self.intruder)
        self.assertEqual(foreign.exception.status_code, 403)

    async def test_historical_uncaptured_inventory_read_is_available_to_its_original_requester(self):
        await self.prepare(captured=False)
        result, _ = await self.observe(self.reader)
        self.assertEqual(result["content_scope"], "retained_tool_payload")
        self.assertIn("operator-only", result["output"])
        self.assertNotIn(PIPING_TOKEN, result["output"])
        with self.assertRaises(HTTPException) as foreign:
            await self.observe(self.intruder)
        self.assertEqual(foreign.exception.status_code, 403)

    async def test_historical_captured_inventory_read_fails_closed_after_rotation(self):
        await self.prepare(captured=True)
        self.rotate()
        with self.assertRaises(HTTPException) as error:
            await self.observe(self.reader)
        self.assertEqual(error.exception.status_code, 403)

    async def test_historical_captured_inventory_read_fails_closed_after_revocation(self):
        await self.prepare(captured=True)
        self.revoke()
        with self.assertRaises(HTTPException) as error:
            await self.observe(self.reader)
        self.assertEqual(error.exception.status_code, 403)

    async def test_historical_uncaptured_inventory_read_fails_closed_after_rotation(self):
        await self.prepare(captured=False)
        self.rotate()
        with self.assertRaises(HTTPException) as error:
            await self.observe(self.reader)
        self.assertEqual(error.exception.status_code, 403)

    async def test_historical_uncaptured_inventory_read_fails_closed_after_revocation(self):
        await self.prepare(captured=False)
        self.revoke()
        with self.assertRaises(HTTPException) as error:
            await self.observe(self.reader)
        self.assertEqual(error.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
