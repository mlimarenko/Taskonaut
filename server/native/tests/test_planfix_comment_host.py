"""Exercise saved Planfix comment authority and durable recovery through the host."""

import json
import secrets
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import test_gitlab_account_authority
from app.planfix import COMMENT_OPERATION
from fastapi import FastAPI, HTTPException
from native.tests.connection_instances import catalog_grants, enroll, seed_instance
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select
from test_planfix_connection import BASE, PROJECT, client_factory, comment, task

from taskonaut.agent_graph_contracts import AgentGraphDefinition
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation
from taskonaut.connector_effects import load_evidence, reconcile_effect
from taskonaut.effects import PendingEffectError
from taskonaut.models import Effect, Session, Turn
from taskonaut.planfix_comment_admission import planfix_comment_target
from taskonaut.product_connections import routes
from taskonaut.target_claim_models import TargetClaim


class PlanfixCommentHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        self.calls = []
        self.created = None
        self.lose_reply = False
        self.app = FastAPI()
        self.app.include_router(routes(self.service))
        client_patch = patch("app.planfix.httpx.AsyncClient", new=client_factory(self.provider))
        client_patch.start()
        self.addCleanup(client_patch.stop)
        self.client = await self.enterAsyncContext(self.original_client(
            transport=httpx.ASGITransport(app=self.app), base_url="https://taskonaut.example.test",
        ))
        self.read_credential, self.write_credential = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.reader_id = seed_instance(self.store, "planfix", str(uuid4()), "Read tasks")
        self.writer_id = seed_instance(self.store, "planfix", str(uuid4()), "Post comments")
        read_body = {"base_url": BASE, "project_numbers": [PROJECT], "token": self.read_credential}
        self.write_body = {**read_body, "token": self.write_credential, "write": True}
        for instance, body in ((self.reader_id, read_body), (self.writer_id, self.write_body)):
            response = await enroll(self.client, instance, body)
            self.assertEqual(response.status_code, 200)
        self.reader, = await catalog_grants(self.service, "actor", self.reader_id)
        self.writer, = await catalog_grants(self.service, "actor", self.writer_id)
        self.assertTrue(self.reader.read_only)
        self.assertFalse(self.writer.read_only)
        self.scope = replace(self.scope, grants=sorted([self.reader, self.writer], key=lambda grant: grant.id))
        self.definition = AgentGraphDefinition.model_validate({
            "id": "planfix-comment", "name": "Post a verified result", "entry_node_id": "read",
            "nodes": [
                {"id": "read", "label": "Read task", "kind": "deterministic",
                 "operation": "planfix_task_read", "grant_id": self.reader.id,
                 "inputs": {"task_id": {"kind": "literal", "value": 5}}, "outputs": ["task_id"],
                 "outcomes": ["read"], "success_outcome": "read"},
                {"id": "comment", "label": "Post result", "kind": "deterministic",
                 "operation": COMMENT_OPERATION, "grant_id": self.writer.id,
                 "inputs": {
                     "task_id": {"kind": "reference", "node_id": "read", "field": "task_id"},
                     "intent": {"kind": "literal", "value": "review-ready"},
                     "description": {"kind": "literal", "value": "The checked change is ready for review."},
                 }, "outputs": ["comment"], "outcomes": ["posted", "stopped"],
                 "success_outcome": "posted", "error_outcome": "stopped"},
            ],
            "edges": [
                {"id": "next", "source_node_id": "read", "on_outcome": "read", "target_node_id": "comment"},
                {"id": "posted", "source_node_id": "comment", "on_outcome": "posted", "target_node_id": None},
                {"id": "revisit", "source_node_id": "comment", "on_outcome": "stopped", "target_node_id": "comment"},
            ],
        })
        self.graphs = self.database.graphs
        self.graphs.validate(self.definition, self.user)
        await self.prepare(self.scope)
        self.calls.clear()
        self.objects = SimpleNamespace(put=AsyncMock(return_value="fixture-conversation"))

    async def prepare(self, scope, *, new=False):
        pins = self.graphs.route_pins(self.definition)
        turn_id = scope.turn_id
        prompt = self.database.security.seal("fixture")
        async with self.database.sessions.begin() as db:
            if new:
                db.add(Session(id=scope.session_id, owner_id=scope.actor_id, model=scope.model, visibility="private",
                               status="running", active_turn=turn_id, workspace_scope=scope.workspace_key))
                await db.flush()
                turn = Turn(id=turn_id, session_id=scope.session_id, actor_id=scope.actor_id, model=scope.model,
                            status="running", request_key=turn_id, request_fingerprint=turn_id,
                            workflow_id=turn_id, prompt=prompt)
                db.add(turn)
                await db.flush()
            else:
                turn = await db.get(Turn, turn_id)
            turn.prompt = prompt
            turn.connections = json.dumps([grant.id for grant in scope.grants])
            db.add(AgentGraphAdmission(
                turn_id=turn_id, root_turn_id=turn_id, graph_id=self.definition.id, revision=1,
                revision_digest="a" * 64, manifest=self.definition.model_dump_json(),
                routes=pins, manifest_digest=self.graphs.manifest_digest(self.definition, pins),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id=turn_id, node_id="read", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id=turn_id, ordinal=1, node_id="read"))

    def provider(self, request):
        self.assertEqual(request.url.host, "acme.planfix.com")
        path = request.url.path.removeprefix("/rest/")
        self.calls.append((request.method, path))
        if path.startswith("project/") and request.method == "GET":
            payload = {"project": {"id": int(path.split("/")[1])}}
        elif path == "task/list" and request.method == "POST":
            payload = {"tasks": []}
        elif path == "task/5" and request.method == "GET":
            payload = {"task": task()}
        elif path == "task/5/comments/" and request.method == "POST":
            self.assertTrue(secrets.compare_digest(
                request.headers["Authorization"], f"Bearer {self.write_credential}",
            ))
            body = json.loads(request.content)
            self.assertEqual(body["sourceObjectId"], request.headers["Idempotency-Key"])
            self.created = comment(description=body["description"], sourceObjectId=body["sourceObjectId"])
            if self.lose_reply:
                raise httpx.ReadTimeout("Lost the synthetic reply", request=request)
            return httpx.Response(201, json={"result": "success", "id": self.created["id"]})
        elif path == "comment/11" and request.method == "GET":
            payload = {"comment": self.created}
        elif path == "task/5/comments/list" and request.method == "POST":
            payload = {"comments": [self.created] if self.created else []}
        else:
            self.fail(f"Unexpected Planfix operation: {request.method} {path}")
        return httpx.Response(200, json={"result": "success", **payload})

    async def visit(self, scope):
        async with self.database.sessions() as db:
            binding, _ = await self.graphs.binding(db, scope.turn_id)
        scope = replace(scope, graph=binding)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            return scope, await self.graphs.execute_deterministic(scope, scope.turn_id)

    async def advance(self, scope, output):
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.turn_id)).decode()
        return await self.graphs.complete(scope, output, conversation, self.objects)

    async def read_then_comment(self, scope):
        scope, output = await self.visit(scope)
        self.assertEqual(output.data["task_id"], 5)
        self.assertFalse(await self.advance(scope, output))
        return await self.visit(scope)

    async def test_saved_read_and_comment_use_separate_grants_and_confirm_one_write(self):
        scope, output = await self.read_then_comment(self.scope)
        self.assertEqual((output.outcome, output.data["comment"]["id"]), ("posted", 11))
        self.assertEqual(self.calls.count(("POST", "task/5/comments/")), 1)
        self.assertIn(("GET", "comment/11"), self.calls)
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect))).one()
            receipt = load_evidence(self.database, row)
            claim = await db.scalar(select(TargetClaim).where(TargetClaim.intent == COMMENT_OPERATION))
            self.assertEqual((row.state, receipt.observations[-1].outcome, claim.effect),
                             ("confirmed", "confirmed", "publish"))
            self.assertEqual(receipt.dispatch.payload["sourceObjectId"], self.created["sourceObjectId"])
        requests = list(self.calls)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            recovered = await self.graphs.recover_deterministic(scope, scope.turn_id)
        self.assertEqual(recovered, output)
        self.assertEqual(self.calls, requests)
        policy = ConnectionPolicy.model_validate(self.writer.policy)
        self.assertIsNone(admitted_catalog_operation(SelectedConnection(self.writer, policy), COMMENT_OPERATION))

    async def test_lost_reply_blocks_another_visit_and_reconciles_without_a_second_write(self):
        self.lose_reply = True
        scope, outcome = await self.read_then_comment(self.scope)
        self.assertEqual(outcome.outcome, "stopped")
        async with self.database.sessions() as db:
            effect = (await db.scalars(select(Effect))).one()
            identity = effect.id
            saved = load_evidence(self.database, effect)
            self.assertIsNone(saved.acknowledgement)
            self.assertEqual(saved.observations[-1].outcome, "unknown")
        self.assertFalse(await self.advance(scope, outcome))
        with self.assertRaises(PendingEffectError):
            await self.visit(self.scope)
        self.assertEqual(self.calls.count(("POST", "task/5/comments/")), 1)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).status = "failed"
            (await db.get(Session, "session")).active_turn = None
        observed = await reconcile_effect(self.database, self.service, self.user, identity)
        self.assertEqual(observed.observation.outcome, "confirmed")
        self.assertIn(("POST", "task/5/comments/list"), self.calls)  # Provider list operation is read-only.
        following = replace(self.scope, session_id="following", turn_id="following-turn")
        await self.prepare(following, new=True)
        _, repeat = await self.read_then_comment(following)
        self.assertEqual(repeat.outcome, "stopped")
        async with self.database.sessions() as db:
            later = await db.scalar(select(Effect).where(Effect.turn_id == following.turn_id))
            self.assertEqual(later.state, "not_dispatched")
        self.assertEqual(self.calls.count(("POST", "task/5/comments/")), 1)

    async def test_rejects_literal_task_target_and_unapproved_consent_changes(self):
        data = self.definition.model_dump()
        data["nodes"][-1]["inputs"]["task_id"] = {"kind": "literal", "value": 5}
        with self.assertRaises(HTTPException) as refused:
            self.graphs.validate(AgentGraphDefinition.model_validate(data), self.user)
        self.assertEqual(refused.exception.status_code, 422)
        self.assertEqual(self.calls, [])
        for invalid in ({**self.write_body, "project_numbers": [PROJECT, 8]}, {**self.write_body, "write": "true"}):
            rejected = await enroll(self.client, self.writer_id, invalid)
            self.assertEqual(rejected.status_code, 422)
        updated = await self.client.put(
            f"/api/product/connections/{self.writer_id}/settings", json={"project_numbers": [8]},
        )
        self.assertEqual(updated.status_code, 200)
        current, = await catalog_grants(self.service, "actor", self.writer_id)
        self.assertTrue(current.read_only)
        self.assertNotEqual(current.id, self.writer.id)
        self.assertEqual(current.policy["product"]["project_id"], 8)

    def test_publication_fence_survives_replacement_and_rejects_a_foreign_read(self):
        args = {"task_id": 5, "intent": "review-ready", "description": "First result"}
        target = planfix_comment_target(self.writer, self.reader, args)
        replacement = replace(self.writer, id=str(uuid4()))
        self.assertEqual(
            target, planfix_comment_target(replacement, self.reader, {**args, "description": "Changed result"}),
        )
        self.assertNotEqual(target, planfix_comment_target(self.writer, self.reader, {**args, "task_id": 6}))
        foreign = replace(self.reader, policy={
            **self.reader.policy, "product": {**self.reader.policy["product"], "project_id": 8},
        })
        with self.assertRaises(PermissionError):
            planfix_comment_target(self.writer, foreign, args)

    async def test_catalog_distinguishes_comment_consent_from_old_read_only_credentials(self):
        labels = {row["id"]: row["identity"] for row in self.service.connectors.list()}
        self.assertIn("read-only", labels[self.reader_id])
        self.assertIn("post comments", labels[self.writer_id])
        refused = await self.client.patch(f"/api/product/connections/{self.reader_id}/policy", json={
            "enabled": True, "read_only": False, "excluded_tools": [],
        })
        self.assertEqual(refused.status_code, 422)
        self.assertEqual(await catalog_grants(self.service, "actor", self.reader_id), [self.reader])
