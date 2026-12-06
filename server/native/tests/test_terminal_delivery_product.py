"""Private delivery from real gate decisions through mocked GitLab mutations."""

import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx
from app.connection_authority import set_policy
from fastapi import HTTPException
from native.tests.test_gitlab_account_authority import AccountAuthorityTests
from native.tests.test_graph_evidence_gate import terminal_delivery_graph
from pydantic_ai import Conversation, ConversationTypeAdapter, RunContext
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from taskonaut.agent import Authority, make_agent
from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphReference, NodeResult
from taskonaut.agent_graph_evidence import decider_gate, record_decision, subject_version
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.effects import EffectReceipts
from taskonaut.goal_tools import GoalCapability
from taskonaut.models import Session, Turn, User
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores


class TerminalDeliveryProductTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await AccountAuthorityTests.asyncSetUp(self)

    async def delivery(self, *, unknown=False, wrong_project=False, wrong_source=False, revoked=False,
                       repair=False, internal=False, latest=False, change_latest=False):
        stores = NativeStores(self.database.settings)
        await stores.start()
        self.addAsyncCleanup(stores.close)
        objects = ObjectStore(self.database.settings, self.database.security)
        await asyncio.to_thread(
            make_agent, self.database.settings, self.database, stores, objects, models={"test": TestModel()},
        )
        value = terminal_delivery_graph()
        for node in value["nodes"]:
            if node["kind"] == "agent":
                node["selection"]["model"] = "test"
            if node["id"] == "gate":
                node["delivery"]["grant_id"] = self.grant.id
                node["delivery"]["project_id"] = "9876"
                node["delivery"]["follow_latest"] = latest
        target_node = dict(value["nodes"][0])
        target_node["tools"] = [
            {"kind": "connector", "operation": operation, "grant_id": self.grant.id, "required": True}
            for operation in (
                "gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree",
                "gitlab_repository_commits", "gitlab_repository_file",
                "gitlab_create_commit", "gitlab_create_merge_request",
            )
        ] + [
            {"kind": "builtin", "name": "get_goal", "required": True},
            {"kind": "builtin", "name": "submit_acceptance_candidate", "required": True},
        ]
        target = AgentGraphDefinition.model_validate({
            "id": "delivery-process", "name": "Delivery", "internal": internal, "entry_node_id": "author",
            "nodes": [target_node],
            "edges": [{"id": "end", "source_node_id": "author", "on_outcome": "ready", "target_node_id": None}],
        })
        source = AgentGraphDefinition.model_validate(value)
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            for definition in (target, source):
                draft = await self.database.graphs.save(definition, 0, actor, transaction=db)
                await self.database.graphs.publish(definition.id, draft.version, actor, transaction=db)
                if definition.id == target.id and latest:
                    await self.database.graphs.publish(definition.id, draft.version + 1, actor, transaction=db)
        actor = await self.database.user("actor")
        session = await self.database.create_session(actor, NewSession(visibility="private"))
        root = await self.database.submit(actor, session.id, NewMessage(
            prompt="Plan task", request_key="root-probe", graph=GraphReference(id=source.id, revision=1),
        ), chat_launch=True)
        self.assertEqual(json.loads(root.connections), [])
        async with self.database.sessions.begin() as db:
            row = await db.get(Session, session.id)
            row.active_turn, row.status = root.id, "queued"
            (await db.get(Turn, root.id)).status = "starting"
        root_prepared = await self.database.prepare(root.id)

        async def visit(ordinal):
            return await self.database.graphs.begin(
                await self.database.prepare(root.id, root_visit=ordinal), objects,
            )

        async def settle(prepared, result):
            conversation = ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=prepared.scope.conversation_id),
            ).decode()
            await self.database.graphs.complete(prepared.scope, result, conversation, objects)

        author = await visit(1)
        await settle(author, NodeResult(outcome="ready", summary="Plan", data={"plan": "Approved implementation plan"}))
        frontier = await self.database.graphs.frontier(root.id, objects)
        self.assertEqual(frontier.ready_visits, (2, 3))
        for ordinal in (2, 3):
            review = await visit(ordinal)
            self.assertEqual(review.scope.grants, [])
            self.assertIsNone(review.workspace)
            async with self.database.sessions.begin() as db:
                await self.database.authorize_scope(review.scope, db=db)
                _, definition, _ = await self.database.graphs.definition_for(db, review.scope.turn_id)
                gate = decider_gate(definition, review.scope.graph.node_id)
                version = await subject_version(db, self.database, review.scope, definition, gate)
                await record_decision(
                    db, self.database, review.scope, definition, gate, version, "accepted", "Reviewed the exact plan.",
                )
            await settle(review, NodeResult(outcome="done", summary="Reviewed"))
        frontier = await self.database.graphs.frontier(root.id, objects)
        gate = await visit(frontier.ready_visits[0])
        result = await self.database.graphs.execute_evidence_gate(gate.scope, root.id)
        self.assertEqual(result.outcome, "approved")
        await settle(gate, result)
        self.assertEqual((await self.database.graphs.frontier(root.id, objects)).status, "completed")
        root_scope = replace(root_prepared.scope, graph=gate.scope.graph)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=root_scope.conversation_id)).decode()
        self.assertTrue(await self.database.save_result(
            root_scope, conversation=conversation, output="Approved", workspace=None, usage={},
        ))
        if change_latest:
            async with self.database.sessions.begin() as db:
                await self.database.graphs.publish(target.id, 3, actor, transaction=db)
                with self.assertRaises(PermissionError):
                    await self.database.graphs.lock_terminal_delivery_pin(db, root.id)
            return
        from taskonaut.agent_graph_runtime import terminal_delivery

        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=self.database)):
            child_id = await terminal_delivery(root.id)
            self.assertEqual(await terminal_delivery(root.id), child_id)
        if latest:
            async with self.database.sessions() as db:
                self.assertEqual((await db.get(AgentGraphAdmission, child_id)).revision, 2)
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, child_id)
        prepared = await self.database.prepare(child_id)
        scope, grant = prepared.scope, prepared.scope.grants[0]
        context = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                             tool_call_id="read-goal", metadata={})
        capability = await GoalCapability(self.database.goals).for_run(context)
        goal = (await capability.get_toolset().tools["get_goal"].function(context))["goal"]
        self.assertEqual(goal["objective"], "Approved implementation plan")
        delivery_target = goal["contract"]["terms"]["acceptance_policy"]
        self.assertEqual((delivery_target["project_id"], delivery_target["target_branch"]), ("9876", "main"))
        self.assertIsNotNone(scope.goal_contract.terms.acceptance_policy.external_decision)
        self.assertEqual(scope.goal_contract.terms.acceptance_policy.structured_review.kind, "technical_product")
        self.client_patch.stop()
        branch, saved_mr, posts = {}, {}, []
        base, head, repair_head, content = "a" * 40, "b" * 40, "c" * 40, "Implemented"
        branch_head = {"id": head}

        def respond(request):
            path = unquote(request.url.path).removeprefix("/installation/api/v4")
            if request.method == "GET" and path == "/projects/9876":
                return httpx.Response(200, json={"id": 9876, "default_branch": "main"})
            if request.method == "GET" and path == "/projects/9876/repository/branches/main":
                return httpx.Response(200, json={"name": "main", "commit": {"id": base}})
            if request.method == "GET" and path == f"/projects/9876/repository/commits/{base}":
                return httpx.Response(200, json={"id": base})
            if request.method == "GET" and "/repository/branches/" in path:
                name = path.split("/repository/branches/", 1)[1]
                return (httpx.Response(200, json={"name": name, "protected": False, "commit": branch_head})
                        if branch.get("name") == name else httpx.Response(404))
            if request.method == "GET" and "/repository/files/" in path:
                ref = request.url.params.get("ref")
                file_content = "Repaired" if ref == repair_head else content
                return (httpx.Response(200, json={
                    "file_path": "plan.txt",
                    "content_sha256": hashlib.sha256(file_content.encode()).hexdigest(),
                    "last_commit_id": repair_head if ref == repair_head else head,
                }) if branch else httpx.Response(404))
            if request.method == "POST" and path == "/projects/9876/repository/commits":
                payload = json.loads(request.content)
                branch["name"] = payload["branch"]
                posts.append(path)
                if unknown:
                    raise httpx.ReadTimeout("Synthetic lost acknowledgement", request=request)
                if payload["start_sha"] == base:
                    commit_id = head
                elif payload["start_sha"] == head:
                    commit_id = repair_head
                else:
                    return httpx.Response(400, json={"message": "Synthetic non-head start_sha"})
                branch_head["id"] = commit_id
                return httpx.Response(201, json={
                    "id": commit_id, "parent_ids": [payload["start_sha"]], "message": payload["commit_message"],
                })
            if request.method == "GET" and path == f"/projects/9876/repository/commits/{head}":
                return httpx.Response(200, json={"id": head, "parent_ids": [base], "message": "Implement plan"})
            if request.method == "GET" and path == f"/projects/9876/repository/commits/{repair_head}":
                return httpx.Response(200, json={"id": repair_head, "parent_ids": [head], "message": "Repair CI"})
            if request.method == "GET" and path == "/projects/9876/merge_requests":
                return httpx.Response(200, json=[])
            if request.method == "POST" and path == "/projects/9876/merge_requests":
                posts.append(path)
                saved_mr.update(json.loads(request.content), id=500, iid=5, project_id=9876,
                                source_project_id=9876, target_project_id=9876, sha=branch_head["id"],
                                state="opened", updated_at="2026-01-01T00:00:00Z")
                return httpx.Response(201, json=saved_mr)
            if request.method == "GET" and path == "/projects/9876/merge_requests/5":
                return httpx.Response(200, json=saved_mr)
            raise AssertionError(f"Unexpected synthetic request: {request.method} {path}")

        client_patch = patch(
            "app.gitlab.httpx.AsyncClient",
            side_effect=lambda **kw: self.original_client(transport=httpx.MockTransport(respond), **kw),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)
        args = {
            "project_id": "9877" if wrong_project else delivery_target["project_id"],
            "start_sha": base, "commit_message": "Implement plan",
            "actions": [{"action": "create", "file_path": "plan.txt", "content": content}],
        }
        toolset = self.service._canonical_tools(scope, grant)
        authority = Authority(self.database)
        invocation = {}

        async def invoke(operation, arguments, call_id):
            name = f"gitlab_{grant.id[:8]}_{operation.removeprefix('gitlab_')}"
            definition = replace(toolset.tools[operation.removeprefix("gitlab_")].tool_def, name=name)
            ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                             tool_call_id=call_id, metadata={})
            invocation[call_id] = ctx
            call = ToolCallPart(name, arguments, tool_call_id=call_id)
            await authority.before_tool_execute(ctx, call=call, tool_def=definition, args=arguments)
            await EffectReceipts(self.database).before_tool_execute(ctx, call=call, tool_def=definition, args=arguments)
            return ctx, await self.service.execution.tool(scope, grant, operation, arguments, ctx=ctx)

        if revoked:
            await asyncio.to_thread(set_policy, self.store, self.service.security, self.gitlab, True, True)
            with self.assertRaises((PermissionError, HTTPException, ToolFailed)):
                await invoke("gitlab_create_commit", args, "commit-1")
            self.assertEqual(posts, [])
            return
        _, project = await invoke("gitlab_project", {"project_id": "9876"}, "read-project")
        self.assertEqual(project["id"], 9876)
        foreign_reads = (
            ("gitlab_project", {}),
            ("gitlab_repository_branch", {"branch": "main"}),
            ("gitlab_repository_tree", {"ref": "main"}),
            ("gitlab_repository_commits", {"ref": "main"}),
            ("gitlab_repository_file", {"ref": "main", "file_path": "plan.txt"}),
        )
        for index, (operation, extra) in enumerate(foreign_reads):
            with self.subTest(operation=operation), self.assertRaises(PermissionError):
                await invoke(operation, {"project_id": "9877", **extra}, f"read-foreign-{index}")
        if wrong_project:
            with self.assertRaises(PermissionError):
                await invoke("gitlab_create_commit", args, "commit-1")
            self.assertEqual(posts, [])
            return
        if unknown:
            with self.assertRaises(ToolFailed):
                await invoke("gitlab_create_commit", args, "commit-1")
            retained = await self.service.execution.tool(
                scope, grant, "gitlab_create_commit", args, ctx=invocation["commit-1"],
            )
            self.assertIn("retained_effect", retained)
            self.assertEqual(posts, ["/projects/9876/repository/commits"])
            return
        _, committed = await invoke("gitlab_create_commit", args, "commit-1")
        self.assertEqual(committed["id"], head)
        with self.assertRaises(ToolFailed):
            await invoke("gitlab_create_commit", args, "commit-2")
        final_head = head
        if repair:
            repair_args = {
                "project_id": "9876", "start_sha": head, "commit_message": "Repair CI",
                "branch": branch["name"],
                "actions": [{"action": "update", "file_path": "plan.txt",
                             "content": "Repaired", "last_commit_id": head}],
            }
            _, repaired = await invoke("gitlab_create_commit", repair_args, "commit-repair")
            self.assertEqual(repaired["id"], repair_head)
            with self.assertRaises(ToolFailed):
                await invoke("gitlab_create_commit", repair_args, "commit-repair-2")
            final_head = repair_head
        mr = {"project_id": delivery_target["project_id"], "source_branch": branch["name"],
              "target_branch": delivery_target["target_branch"],
              "title": "Deliver plan", "description": "Approved"}
        if wrong_source:
            with self.assertRaises(PermissionError):
                await invoke("gitlab_create_merge_request", {**mr, "source_branch": "foreign"}, "mr-foreign")
            self.assertEqual(posts, ["/projects/9876/repository/commits"])
            return
        _, created = await invoke("gitlab_create_merge_request", mr, "mr-1")
        self.assertEqual(created["iid"], 5)
        with self.assertRaises(ToolFailed):
            await invoke("gitlab_create_merge_request", mr, "mr-2")
        expected_posts = ["/projects/9876/repository/commits"]
        if repair:
            expected_posts.append("/projects/9876/repository/commits")
        expected_posts.append("/projects/9876/merge_requests")
        self.assertEqual(posts, expected_posts)
        facts = {
            "project_id": "9876", "iid": 5, "mr_id": 500, "source_branch": branch["name"],
            "target_branch": "main", "sha": final_head, "pipeline_id": 3, "pipeline_source": "merge_request_event",
            "target_protected": True, "state": "opened", "web_url": None,
        }
        with patch.object(self.database.acceptance, "_delivery_facts", new_callable=AsyncMock, return_value=facts):
            with self.assertRaises(PermissionError):
                await self.database.acceptance.submit(
                    scope, run_id=scope.root_run_id, call_id="accept-bad", input_id=child_id,
                    sha=final_head, report="Implemented plan", evidence=(), merge_request_iid=6,
                )
            submission = await self.database.acceptance.submit(
                scope, run_id=scope.root_run_id, call_id="accept-1", input_id=child_id,
                sha=final_head, report="Implemented plan", evidence=(), merge_request_iid=5,
            )
        self.assertTrue(submission)

    async def test_exact_delivery(self):
        await self.delivery()

    async def test_internal_delivery_follows_latest(self):
        await self.delivery(internal=True, latest=True)

    async def test_follow_latest_refuses_changed_revision(self):
        await self.delivery(internal=True, latest=True, change_latest=True)

    async def test_ci_repair_commit(self):
        await self.delivery(repair=True)

    async def test_unknown_commit_ack(self):
        await self.delivery(unknown=True)

    async def test_foreign_project(self):
        await self.delivery(wrong_project=True)

    async def test_revoked_grant(self):
        await self.delivery(revoked=True)

    async def test_foreign_source(self):
        await self.delivery(wrong_source=True)
