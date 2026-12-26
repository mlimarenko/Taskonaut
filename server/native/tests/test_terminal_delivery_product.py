"""Delivery with an isolated private child and mocked GitLab mutations."""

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
from native.tests.asyncio_debug import configure_loop_debug
from native.tests.test_gitlab_account_authority import AccountAuthorityFixture
from native.tests.test_graph_evidence_gate import terminal_delivery_graph
from pydantic import MISSING
from pydantic_ai import Conversation, ConversationTypeAdapter, RunContext
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import select

from taskonaut.acceptance import ReviewerIdentity, ReviewReceipt, acceptance_gap
from taskonaut.acceptance_contracts import DeliverySubject, ReviewJudgment
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from taskonaut.acceptance_service import AcceptanceSummary, ReviewOpinion, settlement_summary
from taskonaut.agent import Authority, make_agent
from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    GraphReference,
    NodeResult,
    TerminalGateDelivery,
)
from taskonaut.agent_graph_delivery_result import terminal_delivery_results
from taskonaut.agent_graph_evidence import decider_gate, record_decision, subject_version
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.api import COOKIE, create_app
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.effects import EffectReceipts
from taskonaut.goal_models import Goal
from taskonaut.goal_tools import GoalCapability
from taskonaut.models import Session, Turn, User
from taskonaut.runtime import Runtime
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores


class DeliveryTextTests(unittest.TestCase):
    def test_static_plan_requires_bounded_nonblank_text(self):
        from taskonaut.agent_graph_delivery_plan import approved_delivery_text
        from taskonaut.goal_contracts import MAX_GOAL_OBJECTIVE_CHARS

        self.assertEqual(approved_delivery_text("Plan"), "Plan")
        for value in ("", "  ", "x" * (MAX_GOAL_OBJECTIVE_CHARS + 1), None):
            with self.subTest(value=repr(value)[:20]), self.assertRaises(PermissionError):
                approved_delivery_text(value)


class TerminalDeliveryProductTests(unittest.IsolatedAsyncioTestCase):
    tracker_parameters = None

    async def asyncSetUp(self):
        configure_loop_debug()
        await AccountAuthorityFixture.asyncSetUp(self)

    async def publish_delivery(self, *, internal=False, latest=False, embedded=False):
        stores = NativeStores(self.database.settings)
        await stores.start()
        self.addAsyncCleanup(stores.close)
        objects = ObjectStore(self.database.settings, self.database.security)
        await asyncio.to_thread(
            make_agent, self.database.settings, self.database, stores, objects, models={"test": TestModel()},
        )
        value = terminal_delivery_graph()
        if self.tracker_parameters:
            value["parameters"] = [{"key": key, "label": key, "type": "string", "required": True}
                                   for key in self.tracker_parameters]
            value["nodes"][0]["inputs"].update({
                key: {"kind": "input", "key": key} for key in self.tracker_parameters
            })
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
        if embedded:
            target_node["id"] = "executor"
            target_node["outputs"] = []
            value["executor"] = target_node
            gate = next(node for node in value["nodes"] if node["id"] == "gate")
            if self.tracker_parameters:
                gate["rework"] = {"from_nodes": ["author"], "max_attempts": 2}
            gate["delivery"].update(process_id=value["id"], follow_latest=True, project_id=None, target_ref=None)
            value["nodes"][0]["outputs"].append("statement")
            value["artifact_outputs"].append({
                "id": "statement", "node_id": "author", "name": "statement.json", "type": "json",
            })
            value["needs"].append({"node_id": "gate", "source_node_id": "author", "artifact_ids": ["statement"]})
            source = AgentGraphDefinition.model_validate(value)
            async with self.database.sessions.begin() as db:
                actor = await db.get(User, "actor")
                draft = await self.database.graphs.save(source, 0, actor, transaction=db)
                await self.database.graphs.publish(source.id, draft.version, actor, transaction=db)
            return objects, GraphReference(id=source.id, revision=1), source.id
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
        return objects, GraphReference(id=source.id, revision=1), target.id

    async def test_shared_delivery_rejects_foreign_participant(self):
        _, reference, _ = await self.publish_delivery()
        actor = await self.database.user("actor")
        async with self.database.sessions.begin() as db:
            db.add(User(id="other", username="other", display_name="Other", password="unused", role="user"))
        other = await self.database.user("other")
        session = await self.database.create_session(actor, NewSession(visibility="shared"))
        with self.assertRaises((HTTPException, PermissionError)):
            await self.database.submit(other, session.id, NewMessage(
                prompt="Plan task", request_key="denied-other", graph=reference,
            ), chat_launch=True)
        actor.product_principal = SimpleNamespace(individual=False, machine=False)
        with self.assertRaises((HTTPException, PermissionError)):
            await self.database.submit(actor, session.id, NewMessage(
                prompt="Plan task", request_key="denied-team", graph=reference,
            ), chat_launch=True)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(Turn.id).where(Turn.session_id == session.id)))

    async def test_shared_delivery_rejects_a_personally_owned_gitlab_grant(self):
        private = replace(self.grant, policy={
            **self.grant.policy, "product": {**self.grant.policy["product"], "personal_owner": "actor"},
        })
        definition = terminal_delivery_graph()
        gate = next(node for node in definition["nodes"] if node["id"] == "gate")
        delivery = TerminalGateDelivery.model_validate({**gate["delivery"], "grant_id": self.grant.id})
        resolve = AsyncMock(return_value=[private])
        async with self.database.sessions() as db:
            with (patch.object(self.database, "resolve_grants", resolve),
                  self.assertRaisesRegex(PermissionError, "organization GitLab grant")):
                await self.database.graphs.terminal_delivery_grant(db, "actor", delivery, shared=True)
            resolve.assert_awaited_once_with(db, "actor", [self.grant.id], shared_session=True, surface="web")

    async def delivery(self, *, unknown=False, wrong_project=False, wrong_source=False, revoked=False,
                       repair=False, internal=False, latest=False, change_latest=False,
                       shared=False, ci_regression=False, embedded=False, wrong_statement=False, bad_plan=False):
        objects, reference, target_id = await self.publish_delivery(internal=internal, latest=latest, embedded=embedded)
        actor = await self.database.user("actor")
        session = await self.database.create_session(actor, NewSession(visibility="shared" if shared else "private"))
        if self.tracker_parameters:
            async with self.database.sessions.begin() as db:
                db.add(Turn(id="claim-turn", session_id=session.id, actor_id=actor.id, request_key="api:claim",
                            request_fingerprint="claim", workflow_id="claim", prompt=self.database.security.seal("Claim"),
                            model="test", status="completed", result_accepted=True))
        root = await self.database.submit(actor, session.id, NewMessage(
            prompt="Plan task", request_key="root-probe", graph=reference, parameters=self.tracker_parameters,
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
        plan = json.dumps({
            "project_id": "9876", "target_branch": "main", "base_sha": "a" * 40,
            "objective": "Approved implementation plan",
            "single_commit_paths": ["plan.txt"],
        }) if embedded else "Approved implementation plan"
        if bad_plan:
            plan = "Approved implementation plan"
        data = {"plan": plan}
        if embedded:
            data["statement"] = {
                "project_id": "9876", "target_branch": "main", "base_sha": ("d" if wrong_statement else "a") * 40,
            }
        await settle(author, NodeResult(outcome="ready", summary="Plan", data=data))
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
                await self.database.graphs.publish(target_id, 3, actor, transaction=db)
                with self.assertRaises(PermissionError):
                    await self.database.graphs.lock_terminal_delivery_pin(db, root.id)
            return
        from taskonaut.agent_graph_runtime import terminal_delivery

        if wrong_statement or bad_plan:
            with self.assertRaisesRegex(PermissionError, "approved statement" if wrong_statement else "plan is invalid"):
                await self.database.graphs.allocate_terminal_delivery(root.id)
            return
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=self.database)):
            child_id = await terminal_delivery(root.id)
            self.assertEqual(await terminal_delivery(root.id), child_id)
        if latest:
            async with self.database.sessions() as db:
                self.assertEqual((await db.get(AgentGraphAdmission, child_id)).revision, 2)
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, child_id)
        prepared = await self.database.prepare(child_id)
        async with self.database.sessions() as db:
            child_session = await db.get(Session, prepared.scope.session_id)
            self.assertEqual(child_session.visibility, "private")
            if shared:
                other = User(id="viewer", username="viewer", display_name="Viewer", password="unused", role="user")
                with self.assertRaises(HTTPException):
                    await self.database.allowed_session(db, child_session.id, other)
        scope, grant = prepared.scope, prepared.scope.grants[0]
        if embedded:
            async with self.database.sessions() as db:
                admission = await db.get(AgentGraphAdmission, child_id)
                projected = AgentGraphDefinition.model_validate_json(admission.manifest)
                self.assertEqual((admission.graph_id, admission.revision), (reference.id, reference.revision))
                self.assertEqual(projected.entry_node_id, "executor")
                self.assertEqual([node.id for node in projected.nodes], ["executor"])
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
            if request.method == "GET" and path == "/projects/9876/repository/tree":
                return httpx.Response(200, json=[{"type": "blob", "path": "a", "mode": "100644", "id": base}])
            if request.method == "GET" and path == "/projects/9876/repository/archive.tar.gz":
                self.assertEqual(request.url.params["sha"], base)
                return httpx.Response(200, content=b"project snapshot")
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
                # A branch-bound repair validates the exact branch head itself
                # and omits start_sha; a new isolated branch pins its parent.
                parent = payload.get("start_sha", branch_head["id"])
                if parent == base:
                    commit_id = head
                elif parent == head:
                    commit_id = repair_head
                else:
                    return httpx.Response(400, json={"message": "Synthetic non-head start_sha"})
                branch_head["id"] = commit_id
                return httpx.Response(201, json={
                    "id": commit_id, "parent_ids": [parent], "message": payload["commit_message"],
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
            "app.integrations.gitlab.httpx.AsyncClient",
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
        if embedded:
            with self.assertRaisesRegex(PermissionError, "exactly the approved files"):
                await self.service.execution.terminal_delivery_fence(
                    scope, grant, "gitlab_create_commit",
                    {**args, "actions": [{**args["actions"][0], "file_path": "other.txt"}]},
                )
            with self.assertRaisesRegex(PermissionError, "approved plan SHA"):
                await self.service.execution.terminal_delivery_fence(
                    scope, grant, "gitlab_create_commit", {**args, "start_sha": "d" * 40},
                )
        self.assertEqual(posts, [])
        if unknown:
            raw = {**args, "project_id": int(args["project_id"])}
            with self.assertRaises(ToolFailed):
                await invoke("gitlab_create_commit", raw, "commit-1")
            retained = await self.service.execution.tool(
                scope, grant, "gitlab_create_commit", raw, ctx=invocation["commit-1"],
            )
            self.assertIn("retained_effect", retained)
            self.assertEqual(posts, ["/projects/9876/repository/commits"])
            from taskonaut.connector_effects import load_evidence
            from taskonaut.models import Effect
            from taskonaut.integrations.targets import connector_claim_target
            from taskonaut.target_claims import TargetClaimRefused

            async with self.database.sessions.begin() as db:
                turn = await db.get(Turn, scope.turn_id)
                turn.status = "completed"
                pending = await db.scalar(select(Effect).where(Effect.turn_id == scope.turn_id, Effect.state == "pending"))
                dispatch = load_evidence(self.database, pending).dispatch
            intent = connector_claim_target("gitlab_create_commit", args, grant_id=grant.id, provider="gitlab")
            with self.assertRaisesRegex(TargetClaimRefused, "unresolved"):
                await self.database.target_claims.admit(
                    root_scope, target=intent, effect="write", name="gitlab_create_commit", args=args, grant_id=grant.id,
                )
            create = {"project_id": args["project_id"], "source_branch": branch["name"]}
            target = connector_claim_target("gitlab_create_merge_request", create, grant_id=grant.id, provider="gitlab")
            self.assertEqual(dispatch.claim_targets, (intent, target))
            with self.assertRaises(TargetClaimRefused):
                await self.database.target_claims.admit(
                    root_scope, target=target, effect="publish", name="gitlab_create_merge_request",
                    args=create, grant_id=grant.id,
                )
            return
        _, committed = await invoke("gitlab_create_commit", args, "commit-1")
        self.assertEqual(committed["id"], head)
        with self.assertRaises((ToolFailed, PermissionError)):
            await invoke("gitlab_create_commit", args, "commit-2")
        for sha in (head, "d" * 40):
            with self.assertRaisesRegex(PermissionError, "confirmed delivery branch"):
                await self.service.execution.terminal_delivery_fence(
                    scope, grant, "gitlab_create_commit", {**args, "start_sha": sha},
                )
        self.assertEqual(posts, ["/projects/9876/repository/commits"])
        final_head = head
        repair_args = {
            "project_id": "9876", "start_sha": head, "commit_message": "Repair CI",
            "branch": branch["name"],
            "actions": [{"action": "update", "file_path": "plan.txt",
                         "content": "Repaired", "last_commit_id": head}],
        }
        if embedded:
            with self.assertRaisesRegex(PermissionError, "only one commit"):
                await self.service.execution.terminal_delivery_fence(scope, grant, "gitlab_create_commit", repair_args)
        if repair:
            _, repaired = await invoke("gitlab_create_commit", repair_args, "commit-repair")
            self.assertEqual(repaired["id"], repair_head)
            with self.assertRaisesRegex(PermissionError, "last confirmed delivery head"):
                await self.service.execution.terminal_delivery_fence(
                    scope, grant, "gitlab_create_commit", {**repair_args, "start_sha": head},
                )
            fence, _ = await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_commit", {**repair_args, "start_sha": repair_head},
            )
            self.assertIn(":repair:" + repair_head, fence[0])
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
        if not ci_regression:
            with self.assertRaises(ToolFailed):
                await invoke("gitlab_create_merge_request", mr, "mr-2")
        expected_posts = ["/projects/9876/repository/commits"]
        if repair:
            expected_posts.append("/projects/9876/repository/commits")
        expected_posts.append("/projects/9876/merge_requests")
        self.assertEqual(posts, expected_posts)
        async def facts(_policy, _grant, _iid, sha, _authorize, **_kwargs):
            self.assertEqual(sha, branch_head["id"])
            return {
                "project_id": "9876", "iid": 5, "mr_id": 500, "source_branch": branch["name"],
                "target_branch": "main", "sha": sha, "pipeline_id": 3 if sha == repair_head else 2,
                "pipeline_source": "merge_request_event", "target_protected": True, "state": "opened",
                "web_url": "https://git.example.test/installation/team/project/-/merge_requests/5",
            }

        async def read_ci(subject, _grant, authorize):
            await authorize()
            self.assertEqual(subject.base_sha, base)
            self.assertEqual(subject.sha, branch_head["id"])
            failing = ci_regression and subject.sha == head
            pipeline = {
                "id": subject.pipeline_id, "project_id": "9876", "sha": subject.sha,
                "ref": "refs/merge-requests/5/head", "source": "merge_request_event",
                "status": "failed" if failing else "success",
                "web_url": f"https://git.example.test/installation/team/project/-/pipelines/{subject.pipeline_id}",
            }
            return {
                **pipeline, "pipeline": pipeline, "complete": True, "mr_id": 500, "draft": False,
                "jobs": [{"id": 11, "name": "checks:test", "stage": "test", "status": "success",
                          "allow_failure": False}], "trigger_jobs": [],
                "comparison": {"base_sha": base, "base_pipeline_id": 1 if failing else None,
                               "state": "regression" if failing else "green",
                               "checks": ["checks:test"] if failing else [], "degraded": []},
            }

        with (
            patch.object(self.database.acceptance, "_delivery_facts", new=facts),
            patch.object(self.database.acceptance, "observe_delivery_ci", new=read_ci),
        ):
            with self.assertRaises(PermissionError):
                await self.database.acceptance.submit(
                    scope, run_id=scope.root_run_id, call_id="accept-bad", input_id=child_id,
                    sha=final_head, report="Implemented plan", evidence=(), merge_request_iid=6,
                )
            if ci_regression:
                with self.assertRaisesRegex(PermissionError, "regressed: checks:test"):
                    await self.database.acceptance.submit(
                        scope, run_id=scope.root_run_id, call_id="accept-red", input_id=child_id,
                        sha=head, report="Implemented plan", evidence=(), merge_request_iid=5,
                    )
                async with self.database.sessions() as db:
                    self.assertIsNone(await db.scalar(select(AcceptanceSubmission.id)))
                _, repaired = await invoke("gitlab_create_commit", repair_args, "commit-after-red")
                self.assertEqual(repaired["id"], repair_head)
                self.assertEqual(posts, [
                    "/projects/9876/repository/commits", "/projects/9876/merge_requests",
                    "/projects/9876/repository/commits",
                ])
                final_head = repair_head
            submission = await self.database.acceptance.submit(
                scope, run_id=scope.root_run_id, call_id="accept-1", input_id=child_id,
                sha=final_head, report="Implemented plan", evidence=(), merge_request_iid=5,
            )
        self.assertTrue(submission)
        return root, child_id

    async def test_exact_delivery(self):
        await self.delivery()

    async def test_tracker_decision_requires_a_final_independent_review_for_the_pinned_claim(self):
        await self.tracker_decision(accepted=True)

    async def test_rejected_tracker_decision_requires_permitted_rework(self):
        await self.tracker_decision(accepted=False)

    async def tracker_decision(self, *, accepted):
        from taskonaut.acceptance import RequiredCheckResult
        from taskonaut.contracts import RunScope
        from taskonaut.integrations.youtrack_delivery import delivery_decision

        self.tracker_parameters = {
            "youtrack_claim_turn_id": "claim-turn", "youtrack_issue_id": "9-9", "youtrack_claim_comment_id": "7-10",
        }
        root, child_id = await self.delivery(embedded=not accepted)
        scope = RunScope(root.session_id, "settle", "actor", "test")
        acceptance = self.database.acceptance
        async with self.database.sessions.begin() as db:
            submission = (await db.scalars(select(AcceptanceSubmission))).one()
            key = submission.id
            child = await db.get(Turn, child_id)
            child.status, child.result_accepted = "completed", True
            (await db.get(Turn, root.id)).status = "completed"
            goal = await db.get(Goal, child.session_id)
            summary = AcceptanceSummary.model_validate_json(self.database.security.unseal(goal.acceptance_summary))
        with self.assertRaises(PermissionError):
            await delivery_decision(self.database, scope, key)
        actor = await self.database.user("actor")
        reviewer = await self.database.create_session(actor, NewSession(visibility="private"))
        outcome = "accepted" if accepted else "changes_requested"
        judgments = tuple(ReviewJudgment(area=area, verdict=outcome, rationale="Reviewed exact head.")
                          for area in ("technical", "product"))
        opinion = ReviewOpinion(outcome=outcome, reason="Reviewed.", judgments=judgments)
        async with self.database.sessions.begin() as db:
            db.add(Turn(id="review-turn", session_id=reviewer.id, actor_id=actor.id, request_key="review",
                        request_fingerprint="review", workflow_id="review", prompt=root.prompt, model="test",
                        status="completed", result_accepted=True, result_fingerprint="review-result"))
            await db.flush()
            dispatch = await db.get(AcceptanceDispatch, key)
            dispatch.reviewer_session_id, dispatch.reviewer_turn_id = reviewer.id, "review-turn"
            await acceptance.record(db, key, "opinion", "review-turn", {"opinion": opinion.model_dump(mode="json")})
            review, _, fingerprint = await acceptance.assigned_review(db, key)
            await acceptance.record(db, key, "review", reviewer.id, {
                "receipt": review.model_dump(mode="json"), "answer_fingerprint": fingerprint,
            })
            final = summary.model_copy(update={
                "outcome": "accepted" if accepted else "blocked", "pending": False,
                "gaps": () if accepted else (acceptance_gap("review_changes_requested"),),
                "decision_id": acceptance.decision_id(key),
                "required_checks": (RequiredCheckResult(name="checks:test", state="success"),) if accepted else (),
                "review_judgments": judgments, "receipt_references": (review.receipt_id,),
            })
            await acceptance.record(db, key, "decision", "final", final.model_dump(mode="json"))
            await acceptance.reconcile(db, await db.get(AcceptanceSubmission, key), final)
        decision = await delivery_decision(self.database, scope, key)
        self.assertIs(decision.accepted, accepted)
        self.assertEqual((decision.issue_id, decision.claim_turn_id, decision.claim_comment_id), ("9-9", "claim-turn", "7-10"))
        self.assertEqual(decision.reviewer_session_id, reviewer.id)
        self.assertEqual(decision.sha, summary.candidate.subject.sha)
        with (
            patch("taskonaut.integrations.youtrack_delivery.admitted_parameters", return_value={"youtrack_issue_id": "9-9"}),
            self.assertRaisesRegex(PermissionError, "youtrack_claim_turn_id, youtrack_claim_comment_id"),
        ):
            await delivery_decision(self.database, scope, key)
        with self.assertRaises(PermissionError):
            await delivery_decision(self.database, replace(scope, session_id="unrelated"), key)
        async with self.database.sessions.begin() as db:
            await acceptance.record(db, key, "opinion_conflict", "review-turn", {"conflict": True})
        with self.assertRaises(PermissionError):
            await delivery_decision(self.database, scope, key)

    async def test_embedded_executor_delivery(self):
        with (patch.object(self.database.settings, "delivery_checks", True),
              patch("app.delivery_checks.check_delivery", return_value={"passed": ["test"]}) as check):
            await self.delivery(embedded=True)
        check.assert_awaited_once()
        self.assertEqual(check.await_args.args[2:], (
            "9876", "a" * 40, b"project snapshot",
            [{"action": "create", "file_path": "plan.txt", "content": "Implemented"}],
            hashlib.sha256(json.dumps({"a": ["100644", "a" * 40]}).encode()).hexdigest(),
        ))

    async def test_embedded_executor_rejects_mismatched_statement(self):
        await self.delivery(embedded=True, wrong_statement=True)

    async def test_embedded_executor_rejects_plain_text(self):
        await self.delivery(embedded=True, bad_plan=True)

    async def test_return_keeps_empty_connection_set_and_prior_revision(self):
        from taskonaut.agent_graph_connections import resolve_process_connections

        _, reference, _ = await self.publish_delivery(embedded=True)
        actor = await self.database.user("actor")
        await self.database.graphs.publish(reference.id, 2, actor)
        session = await self.database.create_session(actor, NewSession(visibility="private"))
        with patch("taskonaut.agent_graph_connections.resolve_process_connections",
                   wraps=resolve_process_connections) as resolve:
            async with self.database.sessions.begin() as db:
                turn = await self.database.submit(actor, session.id, NewMessage(
                    prompt="Recheck the plan", request_key="graph-delivery-return:previous", graph=reference,
                    connections=[],
                ), db=db, chat_launch=True, selection_is_retained=True)
                self.assertEqual(list(resolve.await_args.kwargs["initial_ids"]), [])
                self.assertEqual(json.loads(turn.connections), [])
                self.assertEqual(await self.database.graphs.selected(db, session.id), reference)

    async def test_embedded_executor_cannot_be_started_by_request_key(self):
        _, reference, _ = await self.publish_delivery(embedded=True)
        actor = await self.database.user("actor")
        session = await self.database.create_session(actor, NewSession(visibility="private"))
        turn = await self.database.submit(actor, session.id, NewMessage(
            prompt="Plan task", request_key="terminal-delivery:forged", graph=reference,
        ), chat_launch=True)
        async with self.database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, turn.id)
            manifest = AgentGraphDefinition.model_validate_json(admission.manifest)
            self.assertEqual(manifest.entry_node_id, "author")

    async def test_shared_delivery_shows_only_the_owner_a_reviewed_merge_request(self):
        set_policy(self.store, self.service.security, self.gitlab, True, False)
        receipt = await self.delivery(shared=True)
        assert receipt is not None
        root, child_id = receipt
        actor = await self.database.user("actor")
        judgments = tuple(ReviewJudgment(area=area, verdict="accepted", rationale="Exact head reviewed.")
                          for area in ("technical", "product"))
        human = acceptance_gap("external_decision_pending")
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, root.id)
            child = await db.get(Turn, child_id)
            assert root is not None and child is not None
            parent = await self.database.allowed_session(db, root.session_id, actor, metadata_only=True)
            goal = await db.get(Goal, child.session_id)
            child_session = await db.get(Session, child.session_id)
            assert goal is not None and goal.acceptance_summary is not None and child_session is not None
            summary = AcceptanceSummary.model_validate_json(self.database.security.unseal(goal.acceptance_summary))
            dispatch = await db.get(AcceptanceDispatch, summary.submission_id)
            assert dispatch is not None
            root.status = "completed"
            child.status = "completed"
            child.result_accepted = True
            other = User(id="viewer", username="viewer", display_name="Viewer", password="unused", role="user")
            db.add(other)
            await db.flush()

            async def project(viewer):
                return await terminal_delivery_results(db, self.database, viewer, parent)

            def save_summary(value, state="waiting_ci"):
                dispatch.state, dispatch.summary = state, value.model_dump_json()
                goal.acceptance_summary = self.database.security.seal(dispatch.summary)

            pending, = await project(actor)
            self.assertEqual(pending.state, "checking")
            assert pending.merge_request is not None
            self.assertEqual(pending.merge_request.iid, 5)

            acceptance = self.database.acceptance
            row, value = await acceptance.load(db, summary.submission_id)
            subject = value.candidate.subject
            assert isinstance(subject, DeliverySubject)
            reviewer = ReviewerIdentity(principal_id="agent:independent", session_id="independent")
            review = ReviewReceipt(receipt_id="review", candidate=value.candidate, issuer="taskonaut:assigned-review",
                                   evidence_reference="review-evidence", reviewer=reviewer,
                                   outcome="accepted", judgments=judgments)
            opinion = ReviewOpinion(outcome="accepted", reason="Reviewed the exact head.", judgments=judgments)
            dispatch.reviewer_turn_id = root.id

            def observation(pipeline_status, check_status, comparison_state):
                pipeline = {"id": subject.pipeline_id, "project_id": subject.project_id, "sha": subject.sha,
                            "ref": f"refs/merge-requests/{subject.iid}/head", "source": subject.pipeline_source,
                            "status": pipeline_status}
                jobs = [{"id": 11, "name": "checks:test", "stage": "test", "status": check_status, "allow_failure": False}]
                if pipeline_status == "running":
                    jobs.append({"id": 12, "name": "advisory", "stage": "test", "status": "running", "allow_failure": True})
                unchanged = comparison_state == "unchanged_failures"
                comparison = {"base_sha": subject.base_sha, "base_pipeline_id": 1 if unchanged else None,
                              "state": comparison_state, "degraded": ["checks:test"] if unchanged else [], "checks": []}
                return {"observation": {**pipeline, "pipeline": pipeline, "complete": True, "jobs": jobs,
                                        "trigger_jobs": [], "comparison": comparison}}

            async def settle(observed):
                with patch.object(acceptance, "check_review_consistency", new=AsyncMock()):
                    decision, is_pending = await acceptance.decision(db, row, value, review, "review-fingerprint",
                                                                     opinion, observed)
                return settlement_summary(submission_id=row.id, candidate=value.candidate, decision=decision,
                                          pending=is_pending, required_checks=decision.required_checks,
                                          review_judgments=judgments)

            comparison_pending = await settle(observation("running", "success", "pending"))
            self.assertEqual(comparison_pending.gaps, (human,))
            self.assertEqual([check.state for check in comparison_pending.required_checks], ["success"])
            no_observation = await settle(None)
            with self.assertRaises(PermissionError):
                await settle(observation("canceled", "success", "unverifiable"))
            ready = await settle(observation("failed", "failed", "unchanged_failures"))
            self.assertEqual(ready.required_checks[0].baseline_pipeline_id, 1)
            self.assertIs(ready.delivery_ci_ready, True)
            for name, unsettled in (
                ("no CI observation", no_observation),
                ("CI comparison pending despite all required jobs passing", comparison_pending),
                ("one judgment", ready.model_copy(update={"review_judgments": judgments[:1]})),
            ):
                with self.subTest(name=name):
                    save_summary(unsettled)
                    info, = await project(actor)
                    self.assertEqual(info.state, "checking")
                    self.assertIsNotNone(info.merge_request)

            save_summary(ready)
            info, = await project(actor)
            self.assertEqual((info.turn_id, info.session_id, info.state),
                             (root.id, child.session_id, "awaiting_decision"))
            self.assertIsNotNone(info.merge_request)
            assert info.merge_request is not None
            self.assertEqual((info.merge_request.iid, info.merge_request.url),
                             (5, "https://git.example.test/installation/team/project/-/merge_requests/5"))
            await self.database.allowed_session(db, parent.id, other, metadata_only=True)
            self.assertEqual(await project(other), [])
            for machine, individual in [(True, True), (False, False)]:
                actor.product_principal = SimpleNamespace(machine=machine, individual=individual)
                self.assertEqual(await project(actor), [])
            del actor.product_principal
            goal.status = "paused"
            paused, = await project(actor)
            self.assertEqual((paused.state, paused.merge_request), ("blocked", None))
            goal.status = "active"
            child_session.archived = True
            archived, = await project(actor)
            self.assertEqual((archived.state, archived.merge_request), ("blocked", None))
            child_session.archived = False
            child.status = "stopped"
            stopped, = await project(actor)
            self.assertEqual((stopped.state, stopped.merge_request), ("blocked", None))
            child.status = "completed"
            goal.status = "blocked"
            blocked, = await project(actor)
            self.assertEqual(blocked.state, "blocked")
            self.assertIsNotNone(blocked.merge_request)
            goal.status = "active"
            foreign = ready.candidate.model_copy(update={
                "subject": ready.candidate.subject.model_copy(update={"sha": "d" * 40}),
            })
            goal.acceptance_summary = self.database.security.seal(
                ready.model_copy(update={"candidate": foreign}).model_dump_json(),
            )
            mismatched, = await project(actor)
            self.assertIsNone(mismatched.merge_request)

            final = ready.model_copy(update={
                "outcome": "accepted", "pending": False, "gaps": (),
                "decision_id": self.database.acceptance.decision_id(ready.submission_id),
                "delivery_ci_ready": MISSING,
            })
            goal.status = "complete"
            child_session.archived = True
            save_summary(final, "accepted")
            unrecorded, = await project(actor)
            self.assertIsNone(unrecorded.merge_request)
            await self.database.acceptance.record(db, final.submission_id, "decision", "final", final.model_dump(mode="json"))
            save_summary(final.model_copy(update={"candidate": foreign}), "accepted")
            substituted, = await project(actor)
            self.assertIsNone(substituted.merge_request)
            save_summary(final, "accepted")
            recorded, = await project(actor)
            self.assertEqual((recorded.state, recorded.merge_request), ("accepted", info.merge_request))

            parent_id = parent.id
            root_id = root.id
            parent.active_turn = None
            parent.status = "completed"
            db.add_all([
                Turn(session_id=parent_id, actor_id=actor.id, request_key=f"later-{n}", request_fingerprint="later",
                     workflow_id=f"later-{n}", prompt=root.prompt, model=root.model, status="completed",
                     created_at="2099-01-01T00:00:00+00:00")
                for n in range(100)
            ])
            owner_cookie, _ = self.database.security.issue_session(actor.id, actor.auth_version)
            viewer_cookie, _ = self.database.security.issue_session(other.id, other.auth_version)

        runtime = Runtime(self.database.settings)
        self.addAsyncCleanup(runtime.close)
        with patch.object(runtime, "database", self.database), patch.object(runtime, "security", self.database.security):
            app = create_app(runtime, run_dispatcher=False)
            async with self.original_client(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                path = f"/api/sessions/{parent_id}?include_activity=false"
                client.cookies.set(COOKIE, owner_cookie)
                response = await client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                self.assertNotIn(root_id, [turn["id"] for turn in data["turns"]])
                self.assertEqual(data["terminal_deliveries"], [recorded.model_dump(mode="json")])
                client.cookies.set(COOKIE, viewer_cookie)
                response = await client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["terminal_deliveries"], [])

    async def test_internal_delivery_follows_latest(self):
        await self.delivery(internal=True, latest=True)

    async def test_follow_latest_refuses_changed_revision(self):
        await self.delivery(internal=True, latest=True, change_latest=True)

    async def test_ci_repair_commit(self):
        await self.delivery(repair=True)

    async def test_ci_regression_returns_to_the_executor_on_the_same_open_mr(self):
        set_policy(self.store, self.service.security, self.gitlab, True, False)
        await self.delivery(ci_regression=True, shared=True)

    async def test_unknown_commit_ack(self):
        await self.delivery(unknown=True)

    async def test_foreign_project(self):
        await self.delivery(wrong_project=True)

    async def test_revoked_grant(self):
        await self.delivery(revoked=True)

    async def test_foreign_source(self):
        await self.delivery(wrong_source=True)
