"""Host-only delivery grant selection against the native product catalog."""

import asyncio
import json
import unittest

from app.connection_authority import set_policy
from fastapi import HTTPException
from native.tests.connection_instances import catalog_grants
from native.tests.test_gitlab_account_authority import AccountAuthorityFixture
from native.tests.test_graph_evidence_gate import terminal_delivery_graph
from sqlalchemy import select

from taskonaut.agent_graph_contracts import AgentGraphDefinition
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun
from taskonaut.contracts import ExecutionContext, NewSession
from taskonaut.models import Event, Turn, User


class TerminalDeliveryGrantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await AccountAuthorityFixture.asyncSetUp(self)

    async def test_host_pin_keeps_grant_out_of_preparation_and_rechecks_catalog(self):
        source_data = terminal_delivery_graph()
        for node in source_data["nodes"]:
            if node["kind"] == "agent":
                node["selection"]["model"] = "test"
            if node["id"] == "gate":
                node["delivery"]["grant_id"] = self.grant.id
        source = AgentGraphDefinition.model_validate(source_data)
        source_data["nodes"][0]["tools"] = [
            {"kind": "connector", "operation": operation, "grant_id": self.grant.id, "required": True}
            for operation in ("gitlab_create_commit", "gitlab_create_merge_request")
        ] + [
            {"kind": "builtin", "name": "submit_acceptance_candidate", "required": True},
            {"kind": "builtin", "name": "search_tools", "required": False},
        ]
        target = AgentGraphDefinition.model_validate({
            "id": "delivery-process", "name": "Delivery", "entry_node_id": "author",
            "nodes": [source_data["nodes"][0]],
            "edges": [{"id": "end", "source_node_id": "author", "on_outcome": "ready", "target_node_id": None}],
        })
        self.database.graphs.validate_terminal_delivery_target(target, self.grant.id)
        for change in ("foreign-grant", "missing-mr", "generic-api", "missing-candidate", "foreign-builtin",
                       "goal-write", "context-default"):
            altered = target.model_dump(mode="json")
            node = altered["nodes"][0]
            if change == "foreign-grant":
                node["tools"][0]["grant_id"] = "foreign"
            elif change == "missing-mr":
                node["tools"] = [tool for tool in node["tools"] if tool.get("operation") != "gitlab_create_merge_request"]
            elif change == "generic-api":
                node["tools"][0]["operation"] = "gitlab_api_write"
            elif change == "missing-candidate":
                node["tools"] = [tool for tool in node["tools"] if tool["kind"] != "builtin"]
            elif change == "foreign-builtin":
                node["tools"].append({"kind": "builtin", "name": "shell", "required": False})
            elif change == "goal-write":
                node["tools"].append({"kind": "builtin", "name": "update_goal", "required": False})
            else:
                node["connector_tools_default"] = True
                node["tools"] = [tool for tool in node["tools"] if tool["kind"] == "builtin"]
            with self.subTest(change=change), self.assertRaises(PermissionError):
                self.database.graphs.validate_terminal_delivery_target(
                    AgentGraphDefinition.model_validate(altered), self.grant.id,
                )
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await self.database.graphs.save(target, 0, actor, transaction=db)
            await self.database.graphs.publish(target.id, draft.version, actor, transaction=db)
            await self.database.graphs.save(source, 0, actor, transaction=db)
        actor = await self.database.user("actor")

        async def make_pin(identity, definition, *, source_grants=()):
            session = await self.database.create_session(actor, NewSession(visibility="private"))
            async with self.database.sessions.begin() as db:
                turn = Turn(
                    id=identity, session_id=session.id, actor_id=actor.id, model="test",
                    request_key=identity, request_fingerprint=identity, prompt=self.database.security.seal("Plan"),
                    workflow_id=f"workflow-{identity}", connections=json.dumps([g.id for g in source_grants]),
                )
                db.add(turn)
                await db.flush()
                routes = self.database.graphs.route_pins(definition)
                db.add(AgentGraphAdmission(
                    turn_id=turn.id, root_turn_id=turn.id, graph_id=definition.id, revision=1,
                    revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                    manifest_digest=self.database.graphs.manifest_digest(definition, routes),
                    deadline="2099-01-01T00:00:00+00:00",
                ))
                await db.flush()
                await self.database.graphs.pin_terminal_delivery(
                    db, turn, definition, grants=list(source_grants),
                    context=ExecutionContext("private", "web"), web_launch=True,
                )
                db.add(AgentGraphRun(turn_id=turn.id, node_id="gate", visit=1, state="completed"))
                await db.flush()
                event = await db.scalar(select(Event).where(
                    Event.identity == f"graph-terminal-delivery-pin:{turn.id}",
                ))
                return turn.id, json.loads(self.database.security.unseal(event.content))

        root, pin = await make_pin("delivery-root", source)
        self.assertEqual(pin["choices"][0]["grant_revision"], self.grant.revision)
        async with self.database.sessions.begin() as db:
            await self.database.graphs.lock_terminal_delivery_pin(db, root)
        with self.assertRaisesRegex(PermissionError, "must not enter the preparation graph"):
            await make_pin("exposed-root", source, source_grants=(self.grant,))

        await asyncio.to_thread(set_policy, self.store, self.service.security, self.gitlab, True, True)
        async with self.database.sessions.begin() as db:
            with self.assertRaises((HTTPException, PermissionError)):
                await self.database.graphs.lock_terminal_delivery_pin(db, root)
        readonly, = await catalog_grants(self.service, "actor", self.gitlab)
        self.assertTrue(readonly.read_only)
        for name, grant_id in (("readonly", readonly.id), ("missing", "no-such-grant")):
            value = source.model_dump(mode="json")
            next(node for node in value["nodes"] if node["id"] == "gate")["delivery"]["grant_id"] = grant_id
            with self.subTest(name=name), self.assertRaises((HTTPException, PermissionError)):
                await make_pin(f"{name}-root", AgentGraphDefinition.model_validate(value))
        self.assertEqual(self.calls, [])
