"""Issue-scoped product admission and deterministic dispatch with synthetic providers."""

import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_gitlab_account_authority
from fastapi import FastAPI, HTTPException
from native.tests.connection_instances import catalog_grants, connect, seed_instance

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConnectorToolRef,
    DeterministicNode,
    GraphAccessUpdate,
    GraphReference,
    LiteralBinding,
    SubworkflowNode,
    SubworkflowTerminalMap,
    WaitNode,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.api_views import ConnectionView
from taskonaut.connections import scoped_operation_name
from taskonaut.contracts import NewMessage
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Session, Turn, User


class YouTrackIssueScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        connect(self.store, self.service.security, self.youtrack, {
            "base_url": "https://youtrack-one.example.test", "account_scope": "full",
            "token": "synthetic-token-one",
        }, "Synthetic account")
        second = seed_instance(self.store, "youtrack", "10000000-0000-4000-8000-000000000005", "Other")
        connect(self.store, self.service.security, second, {
            "base_url": "https://youtrack-two.example.test", "account_scope": "full",
            "token": "synthetic-token-two",
        }, "Other account")
        finite = seed_instance(self.store, "youtrack", "10000000-0000-4000-8000-000000000006", "Finite")
        connect(self.store, self.service.security, finite, {
            "base_url": "https://youtrack-three.example.test", "project_ids": ["0-1"],
            "token": "synthetic-token-three",
        }, "Finite account")
        self.selected, = await catalog_grants(self.service, "actor", self.youtrack)
        self.other, = await catalog_grants(self.service, "actor", second)
        self.finite, = await catalog_grants(self.service, "actor", finite)
        self.requests = []
        original = httpx.AsyncClient
        self.httpx_client = original

        def respond(request):
            self.requests.append((request.url.host, request.url.path))
            path = request.url.path
            if path in {"/api/issues/ABC-123", "/api/issues/1-123"}:
                return httpx.Response(200, json={
                    "id": "1-123", "idReadable": "ABC-123", "project": {"id": "0-1"},
                    "summary": "Selected", "description": "Synthetic", "updated": 10,
                })
            if path == "/api/issues/1-123/comments":
                return httpx.Response(200, json=[{
                    "id": "4-1", "text": "Provider comment", "author": {"id": "1-8", "name": "Author"},
                }])
            if path == "/api/issues/1-124/comments":
                return httpx.Response(200, json=[])
            if path in {"/api/issues/ABC-124", "/api/issues/1-124"}:
                return httpx.Response(200, json={
                    "id": "1-124", "idReadable": "ABC-124", "project": {"id": "0-1"},
                    "summary": "Other", "description": "Synthetic", "updated": 10,
                })
            raise AssertionError(f"Unexpected synthetic path {path}")

        transport = httpx.MockTransport(respond)
        client_patch = patch("app.integrations.youtrack.httpx.AsyncClient",
                             side_effect=lambda **kw: original(transport=transport, **kw))
        client_patch.start()
        self.addCleanup(client_patch.stop)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)

    async def submit_graph(self, key, requested, *, selected=None, scope_grant=None,
                           operation="youtrack_issue_read", link_depth=0, scoped=True, required=True):
        selected = selected or self.selected
        scope_grant = scope_grant or selected
        node = DeterministicNode(
            id="read", label="Read", operation=operation, grant_id=selected.id,
            inputs=({"issue_id": LiteralBinding(value=requested), "link_depth": LiteralBinding(value=link_depth)}
                    if operation == "youtrack_issue_read" else {"query": LiteralBinding(value=requested)}),
            outputs=("issue",), outcomes=("success",),
        )
        definition = AgentGraphDefinition(
            id=key, name=key, entry_node_id="read", nodes=(node,), require_youtrack_issue=required,
            edges=(AgentEdge(id="end", source_node_id="read", on_outcome="success", target_node_id=None),),
        )
        await self.database.graphs.save(definition, 0, self.user)
        await self.database.graphs.publish(definition.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id=key, owner_id="actor", model="test", visibility="private", surface="web"))
        turn = await self.database.submit(self.user, key, NewMessage(
            prompt="Read one issue", request_key=key, connections=[selected.id],
            graph=GraphReference(id=key, revision=1),
            youtrack_issue={"grant_id": scope_grant.id, "issue_id": "ABC-123"} if scoped else None,
        ))
        async with self.database.sessions.begin() as db:
            current = await db.get(Turn, turn.id)
            current.status = "starting"
            session = await db.get(Session, key)
            session.active_turn, session.status = turn.id, "queued"
        return turn, await self.database.prepare(turn.id)

    async def test_real_admission_and_dispatch_never_read_another_issue_or_instance(self):
        turn, prepared = await self.submit_graph("selected", "ABC-123")
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(result.data["issue"]["idReadable"], "ABC-123")
        self.assertEqual([comment["id"] for comment in result.data["comments"]], ["4-1"])
        self.assertEqual(result.data["next_arguments"], {"issue_id": "ABC-123", "skip": 1, "page_size": 50})
        self.assertFalse(result.data["complete"])
        self.assertTrue(self.requests)
        self.assertTrue(all(host == "youtrack-one.example.test" for host, _ in self.requests))
        self.requests.clear()
        turn, prepared = await self.submit_graph("neighbor", "ABC-124")
        with self.assertRaises(PermissionError), patch(
            "taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service),
        ):
            await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(self.requests, [])
        with self.assertRaises(HTTPException):
            await self.submit_graph("other-instance", "ABC-123", selected=self.other, scope_grant=self.selected)
        with self.assertRaises(HTTPException):
            await self.submit_graph("finite", "ABC-123", selected=self.finite)
        with self.assertRaises(HTTPException):
            await self.submit_graph("search", "ABC", operation="youtrack_issue_search")
        for key, issue, depth in (("internal", "1-123", 0), ("linked", "ABC-123", 1)):
            turn, prepared = await self.submit_graph(key, issue, link_depth=depth)
            with self.assertRaises(PermissionError), patch(
                "taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service),
            ):
                await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(self.requests, [])
        with self.assertRaises(HTTPException):
            await self.submit_graph("missing-selection", "ABC-123", scoped=False)
        with self.assertRaises(HTTPException) as goal_error:
            await self.database.goals.command(self.user, "session", NewMessage(
                prompt="/goal set Read issue", request_key="goal",
                youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"},
            ))
        self.assertEqual(goal_error.exception.status_code, 422)
        self.assertEqual(self.requests, [])
        turn, prepared = await self.submit_graph("independent", "ABC-124", scoped=False, required=False)
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            result = await self.database.graphs.execute_deterministic(prepared.scope, turn.id)
        self.assertEqual(result.data["issue"]["idReadable"], "ABC-124")

    def test_request_identity_and_connection_view(self):
        from pydantic import ValidationError

        from taskonaut.product_continuation import ContinuationRequest
        from taskonaut.swarm_contracts import NewSwarm

        plain = NewMessage(prompt="x", request_key="one")
        explicit_null = NewMessage(prompt="x", request_key="one", youtrack_issue=None)
        scoped = NewMessage(prompt="x", request_key="one",
                            youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"})
        self.assertEqual(plain.request_fingerprint(), explicit_null.request_fingerprint())
        self.assertNotEqual(plain.request_fingerprint(), scoped.request_fingerprint())
        payload = '{"prompt":"x","request_key":"one","model":null,"mode":"when_idle","connections":[],"attachments":[]}'
        previous = json.dumps(["chat", [], None, None, payload], sort_keys=True, separators=(",", ":"))
        self.assertEqual(plain.request_fingerprint(), hashlib.sha256(previous.encode()).hexdigest())
        for request in (NewSwarm, ContinuationRequest):
            with self.subTest(request=request.__name__):
                with self.assertRaises(ValidationError):
                    request.model_validate(scoped.model_dump(mode="json"))
                self.assertNotIn("youtrack_issue", request.model_json_schema()["properties"])
                self.assertNotIn("youtrack_issue", request(prompt="x", request_key="one").model_dump())
        for grant, expected in ((self.selected, True), (self.finite, False)):
            view = ConnectionView(
                id=grant.id, instance_id="instance", name="Synthetic", kind=grant.kind,
                owner_id="actor", shared=True, read_only=grant.read_only, enabled=True,
                revision=grant.revision, policy=grant.policy, source="product",
            )
            self.assertEqual(view.model_dump()["supports_youtrack_issue_scope"], expected)

    async def test_model_facing_dispatch_checks_exact_issue_before_provider(self):
        from pydantic_ai import RunContext
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.usage import RunUsage

        from taskonaut.agent import Authority

        node = AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model="test"),
            tools=(ConnectorToolRef(operation="youtrack_issue_read"),), outcomes=("done",),
        )
        graph = AgentGraphDefinition(
            id="model-scope", name="Model scope", entry_node_id="agent", nodes=(node,),
            require_youtrack_issue=True,
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
        )
        historical = graph.model_dump(mode="json")
        historical.pop("require_youtrack_issue")
        historical_bytes = json.dumps(historical)
        old_graph = AgentGraphDefinition.model_validate(historical)
        expected = hashlib.sha256(json.dumps([historical, {}], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(AgentGraphs.manifest_digest(old_graph, "{}", serialized=historical_bytes), expected)
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="model-scope", owner_id="actor", model="test", visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "model-scope", NewMessage(
            prompt="Read one issue", request_key="model", connections=[self.selected.id],
            graph=GraphReference(id=graph.id, revision=1),
            youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"},
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "model-scope")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        scope, grant = prepared.scope, prepared.scope.grants[0]
        toolset = self.service._canonical_tools(scope, grant)
        name = f"youtrack_{grant.id[:8]}_issue_read"
        definition = replace(toolset.tools["issue_read"].tool_def, name=name)
        authority = Authority(self.database)
        for index, issue in enumerate(("ABC-124", "ABC-123")):
            ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                             tool_call_id=f"call-{index}", metadata={})
            args = {"issue_id": issue}
            call = ToolCallPart(name, args, tool_call_id=f"call-{index}")
            args = await authority.before_tool_execute(ctx, call=call, tool_def=definition, args=args)

            async def handler(arguments, ctx=ctx):
                return await self.service.execution.tool(scope, grant, "youtrack_issue_read", arguments, ctx=ctx)

            if index == 0:
                with self.assertRaises(ToolFailed):
                    await authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
                self.assertEqual(self.requests, [])
            else:
                result = await authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
                self.assertEqual(result["issue"]["idReadable"], "ABC-123")

    async def test_default_graph_allows_gitlab_reads_without_an_issue_and_keeps_issue_scope_strict(self):
        graph = AgentGraphDefinition(
            id="working-profile", name="Working profile", entry_node_id="intake",
            require_youtrack_issue=True,
            nodes=(AgentNode(
                id="intake", label="Intake", selection=ModelSelection(model="test"),
                tools=(
                    ConnectorToolRef(operation="gitlab_project"),
                    ConnectorToolRef(operation="gitlab_create_commit"),
                    ConnectorToolRef(operation="youtrack_issue_read"),
                    ConnectorToolRef(operation="youtrack_issue_search"),
                ),
                outcomes=("done",),
            ),),
            edges=(AgentEdge(id="end", source_node_id="intake", on_outcome="done", target_node_id=None),),
        )
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            await self.database.graphs.select(db, GraphReference(id=graph.id, revision=1))
            db.add(Session(id=graph.id, owner_id="actor", model="test", visibility="private", surface="web"))
        with self.assertRaisesRegex(HTTPException, "Select a YouTrack issue"):
            await self.database.submit(self.user, graph.id, NewMessage(
                prompt="Read these sources", request_key="missing", connections=[self.selected.id, self.grant.id],
            ))
        with self.assertRaisesRegex(HTTPException, "one selected YouTrack grant"):
            await self.database.submit(self.user, graph.id, NewMessage(
                prompt="Read one issue and GitLab", request_key="mixed", connections=[self.selected.id, self.grant.id],
                youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"},
            ))
        turn = await self.database.submit(self.user, graph.id, NewMessage(
            prompt="Read the GitLab project", request_key="git", connections=[self.grant.id],
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, graph.id)
            session.active_turn, session.status = turn.id, "queued"
        scope = (await self.database.prepare(turn.id)).scope
        self.assertEqual(scope.graph.graph, GraphReference(id=graph.id, revision=1))
        project = self.service._canonical_tools(scope, self.grant).tools["project"].tool_def
        async with self.database.sessions() as db:
            authority = await self.database.graphs.authorize_authority(
                db, scope, operation="gitlab_project", grant_id=self.grant.id,
                tool_definition=replace(project, name=scoped_operation_name("gitlab", self.grant.id, "gitlab_project")),
            )
            self.assertEqual(set(authority.tools), {"gitlab_project"})
            self.assertIsNone(authority.youtrack_issue)
            for operation in ("gitlab_create_commit", "youtrack_issue_search", "youtrack_issue_read"):
                with self.assertRaises(PermissionError):
                    await self.database.graphs.authorize_authority(db, scope, operation=operation)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.calls, [])

    async def test_retry_and_pending_answer_keep_the_original_issue_authority(self):
        await self.check_pending_issue_answer(composer=False)

    async def test_plain_chat_reply_resumes_the_original_issue_without_a_new_launch(self):
        await self.check_pending_issue_answer(composer=True)

    async def check_pending_issue_answer(self, *, composer):
        from pydantic_ai import Conversation, ConversationTypeAdapter, DeferredToolRequests, RunContext
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.usage import RunUsage
        from sqlalchemy import func, select

        from taskonaut.agent import Authority
        from taskonaut.agent_graph_models import AgentGraphAdmission
        from taskonaut.questions import text_results

        node = AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model="test"),
            tools=(BuiltinToolRef(name="ask_user_question"),
                   ConnectorToolRef(operation="youtrack_issue_read")), outcomes=("done",),
        )
        graph = AgentGraphDefinition(
            id="retry-scope", name="Retry scope", entry_node_id="agent", nodes=(node,),
            require_youtrack_issue=True,
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
        )
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        unscoped_graph = graph.model_copy(update={"id": "unscoped-wait", "require_youtrack_issue": False})
        await self.database.graphs.save(unscoped_graph, 0, self.user)
        await self.database.graphs.publish(unscoped_graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id=graph.id, owner_id="actor", model="test", visibility="private", surface="web"))
        body = NewMessage(
            prompt="Read one issue", request_key="original", connections=[self.selected.id],
            graph=GraphReference(id=graph.id, revision=1),
            youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"},
        )
        first = await self.database.submit(self.user, graph.id, body)
        self.assertEqual((await self.database.submit(self.user, graph.id, body)).id, first.id)
        with self.assertRaises(HTTPException) as changed:
            await self.database.submit(self.user, graph.id, body.model_copy(update={
                "youtrack_issue": body.youtrack_issue.model_copy(update={"issue_id": "ABC-124"}),
            }))
        self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(self.requests, [])
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, first.id)).status = "starting"
            session = await db.get(Session, graph.id)
            session.active_turn, session.status = first.id, "queued"
        prepared = await self.database.prepare(first.id)
        question = ToolCallPart("ask_user_question", {"questions": [{
            "header": "Question", "question": "Proceed?",
            "options": [{"label": "Yes"}, {"label": "No"}],
        }]}, tool_call_id="question")
        pending = DeferredToolRequests(calls=[question])
        conversation = ConversationTypeAdapter.dump_json(Conversation(deferred_tool_requests=pending)).decode()
        self.assertTrue(await self.database.answers.save_result(
            prepared.scope, conversation=conversation, output="", workspace=None, usage={}, deferred=True,
        ))
        for issue in ("ABC-123", "ABC-124"):
            with self.assertRaises(HTTPException) as invalid:
                await self.database.submit(self.user, graph.id, NewMessage(
                    prompt="answer", request_key=f"answer-{issue}", reply_to=first.id,
                    connections=[self.selected.id], graph=GraphReference(id=graph.id, revision=1),
                    youtrack_issue={"grant_id": self.selected.id, "issue_id": issue},
                ))
            self.assertEqual(invalid.exception.status_code, 422)
        with self.assertRaises(HTTPException) as ambiguous:
            await self.database.submit(self.user, graph.id, NewMessage(
                prompt="answer", request_key="implicit-answer", mode="asap",
                connections=[self.selected.id], graph=GraphReference(id=graph.id, revision=1),
                youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-124"},
            ))
        self.assertEqual(ambiguous.exception.status_code, 409)
        with self.assertRaises(HTTPException) as broad:
            await self.database.submit(self.user, graph.id, NewMessage(
                prompt="answer", request_key="implicit-broad", mode="asap", connections=[self.selected.id],
                graph=GraphReference(id=unscoped_graph.id, revision=1),
            ))
        self.assertEqual(broad.exception.status_code, 409)
        self.assertEqual(self.requests, [])
        answer = text_results(pending, "Proceed")
        if composer:
            reply = NewMessage(prompt="Proceed", reply_to=first.id, request_key="chat-reply")
            resumed = await self.database.submit(self.user, graph.id, reply, chat_launch=True)
            replay = await self.database.submit(self.user, graph.id, reply, chat_launch=True)
        else:
            resumed = await self.database.resume(self.user, graph.id, first.id, "typed-answer", answer)
            replay = await self.database.resume(self.user, graph.id, first.id, "typed-answer", answer)
        self.assertEqual(replay.id, resumed.id)
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, resumed.id)
            self.assertEqual(admission.root_turn_id, first.id)
            count = await db.scalar(select(func.count()).select_from(Turn).where(Turn.session_id == graph.id))
            self.assertEqual(count, 2)
            (await db.get(Turn, resumed.id)).status = "starting"
            session = await db.get(Session, graph.id)
            session.active_turn, session.status = resumed.id, "queued"
        continuation = await self.database.prepare(resumed.id)
        self.assertEqual(continuation.scope.graph.run_id, first.id)
        self.assertEqual(continuation.scope.authority_id, prepared.scope.authority_id)
        async with self.database.sessions() as db:
            policy = await self.database.graphs.authorize_authority(db, continuation.scope)
        self.assertEqual(policy.youtrack_issue.issue_id, "ABC-123")
        scope, grant = continuation.scope, continuation.scope.grants[0]
        toolset = self.service._canonical_tools(scope, grant)
        name = f"youtrack_{grant.id[:8]}_issue_read"
        definition = replace(toolset.tools["issue_read"].tool_def, name=name)
        authority = Authority(self.database)
        for index, issue in enumerate(("ABC-124", "ABC-123")):
            ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                             tool_call_id=f"resume-{index}", metadata={})
            call = ToolCallPart(name, {"issue_id": issue}, tool_call_id=f"resume-{index}")
            args = await authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"issue_id": issue})

            async def handler(arguments, ctx=ctx):
                return await self.service.execution.tool(scope, grant, "youtrack_issue_read", arguments, ctx=ctx)

            if index == 0:
                with self.assertRaises(ToolFailed):
                    await authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
                self.assertEqual(self.requests, [])
            else:
                result = await authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
                self.assertEqual(result["issue"]["idReadable"], "ABC-123")

        requests_after_read = list(self.requests)
        self.assertEqual((await self.database.submit(self.user, graph.id, body)).id, first.id)
        self.assertEqual(self.requests, requests_after_read)
        self.requests.clear()
        async with self.database.sessions.begin() as db:
            db.add(Session(id=unscoped_graph.id, owner_id="actor", model="test", visibility="private", surface="web"))
        unscoped_body = NewMessage(
            prompt="Read", request_key="unscoped", connections=[self.selected.id],
            graph=GraphReference(id=unscoped_graph.id, revision=1),
        )
        unscoped_turn = await self.database.submit(self.user, unscoped_graph.id, unscoped_body)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, unscoped_turn.id)).status = "starting"
            session = await db.get(Session, unscoped_graph.id)
            session.active_turn, session.status = unscoped_turn.id, "queued"
        unscoped_prepared = await self.database.prepare(unscoped_turn.id)
        self.assertTrue(await self.database.answers.save_result(
            unscoped_prepared.scope, conversation=conversation, output="", workspace=None, usage={}, deferred=True,
        ))
        with self.assertRaises(HTTPException) as changed:
            await self.database.submit(self.user, unscoped_graph.id, unscoped_body.model_copy(update={
                "request_key": "issue-during-wait", "mode": "asap", "youtrack_issue": body.youtrack_issue,
            }))
        self.assertEqual(changed.exception.status_code, 409)
        self.assertEqual(self.requests, [])

    async def test_question_wait_resume_retains_exact_issue_or_no_grant(self):
        from pydantic_ai import ConversationTypeAdapter, RunContext
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.models.test import TestModel
        from pydantic_ai.usage import RunUsage

        from taskonaut.agent import Authority
        from taskonaut.agent_graph_wait import GraphWaits
        from taskonaut.graph_wait_deferred import GraphWaitDeferred
        from taskonaut.questions import text_results
        from taskonaut.storage import ObjectStore

        wait = WaitNode(id="clarify", label="Clarify", wait={"kind": "question", "question": "Which details?"},
                        timeout_seconds=30, reason="Clarify", outcomes=("satisfied", "timeout", "unavailable"))
        agent = AgentNode(id="read", label="Read", selection=ModelSelection(model="test"),
                          tools=(ConnectorToolRef(operation="youtrack_issue_read"),), outcomes=("done",))
        for selected in (False, True):
            key = "question-selected" if selected else "question-empty"
            graph = AgentGraphDefinition(
                id=key, name=key, entry_node_id="clarify", nodes=(wait, agent), require_youtrack_issue=True,
                edges=(
                    AgentEdge(id="next", source_node_id="clarify", on_outcome="satisfied", target_node_id="read"),
                    AgentEdge(id="timeout", source_node_id="clarify", on_outcome="timeout", target_node_id=None),
                    AgentEdge(id="unavailable", source_node_id="clarify", on_outcome="unavailable", target_node_id=None),
                    AgentEdge(id="done", source_node_id="read", on_outcome="done", target_node_id=None),
                ),
            )
            await self.database.graphs.save(graph, 0, self.user)
            await self.database.graphs.publish(key, 1, self.user)
            async with self.database.sessions.begin() as db:
                db.add(Session(id=key, owner_id="actor", model="test", visibility="private", surface="web"))
            turn = await self.database.submit(self.user, key, NewMessage(
                prompt="Clarify", request_key=key, graph=GraphReference(id=key, revision=1),
                connections=[self.selected.id] if selected else [],
                youtrack_issue={"grant_id": self.selected.id, "issue_id": "ABC-123"} if selected else None,
            ))
            async with self.database.sessions.begin() as db:
                (await db.get(Turn, turn.id)).status = "starting"
                session = await db.get(Session, key)
                session.active_turn, session.status = turn.id, "queued"
            prepared = await self.database.prepare(turn.id)
            waits = GraphWaits(self.database)
            decision = await waits.advance(prepared.scope, turn.id)
            self.assertEqual(decision.kind, "defer")
            deferred = GraphWaitDeferred(self.database)
            conversation = await deferred.prepare(prepared, decision)
            self.assertTrue(await self.database.answers.save_result(
                prepared.scope, conversation=conversation, output="", workspace=None, usage={}, deferred=True,
            ))
            self.assertEqual(self.requests, [])
            pending = ConversationTypeAdapter.validate_json(conversation).deferred_tool_requests
            resumed = await self.database.resume(self.user, key, turn.id, "answer", text_results(pending, "ABC-124"))
            async with self.database.sessions.begin() as db:
                (await db.get(Turn, resumed.id)).status = "starting"
            continuation = await self.database.prepare(resumed.id)
            self.assertEqual(continuation.scope.graph.run_id, turn.id)
            self.assertEqual(continuation.scope.authority_id, prepared.scope.authority_id)
            decision = await waits.advance(continuation.scope, resumed.id)
            self.assertEqual((decision.kind, decision.result.outcome), ("complete", "satisfied"))
            consumed = await deferred.conversation(continuation)
            objects = ObjectStore(self.database.settings, self.database.security)
            self.assertFalse(await self.database.graphs.complete(continuation.scope, decision.result, consumed, objects))
            successor = await self.database.prepare(resumed.id)
            self.assertEqual(successor.graph_node.id, "read")
            async with self.database.sessions() as db:
                policy = await self.database.graphs.authorize_authority(db, successor.scope)
            self.assertEqual(policy.youtrack_issue.issue_id if policy.youtrack_issue else None,
                             "ABC-123" if selected else None)
            self.assertEqual([grant.id for grant in successor.scope.grants], [self.selected.id] if selected else [])
            self.assertEqual(self.requests, [])
            if selected:
                grant, = successor.scope.grants
                toolset = self.service._canonical_tools(successor.scope, grant)
                name = f"youtrack_{grant.id[:8]}_issue_read"
                definition = replace(toolset.tools["issue_read"].tool_def, name=name)
                authority = Authority(self.database)
                for index, issue in enumerate(("ABC-124", "ABC-123")):
                    ctx = RunContext(deps=successor.scope, model=TestModel(), usage=RunUsage(),
                                     run_id=successor.scope.root_run_id, tool_call_id=f"read-{index}", metadata={})
                    call = ToolCallPart(name, {"issue_id": issue}, tool_call_id=f"read-{index}")
                    args = await authority.before_tool_execute(ctx, call=call, tool_def=definition,
                                                               args={"issue_id": issue})

                    async def handler(arguments, ctx=ctx, scope=successor.scope, grant=grant):
                        return await self.service.execution.tool(
                            scope, grant, "youtrack_issue_read", arguments, ctx=ctx,
                        )

                    if index == 0:
                        with self.assertRaises(ToolFailed):
                            await authority.wrap_tool_execute(
                                ctx, call=call, tool_def=definition, args=args, handler=handler,
                            )
                        self.assertEqual(self.requests, [])
                    else:
                        result = await authority.wrap_tool_execute(
                            ctx, call=call, tool_def=definition, args=args, handler=handler,
                        )
                        self.assertEqual(result["issue"]["idReadable"], "ABC-123")

    def test_issue_node_policy_rejects_other_waits_and_external_paths(self):
        from app.context_contracts import ContextRequirements
        from test_subworkflows import subworkflow_node, workspace_child

        from taskonaut.agent_graph_contracts import ExternalWait, PredicateWait, YouTrackIssueScope
        from taskonaut.integrations.youtrack_issue_scope import compatible_issue_node

        scope = YouTrackIssueScope(grant_id=self.selected.id, issue_id="ABC-123")
        wait = WaitNode(id="wait", label="Wait", wait={"kind": "question", "question": "Clarify?"},
                        timeout_seconds=30, reason="Input", outcomes=("satisfied", "timeout", "unavailable"))
        other_waits = (
            {"kind": "approval", "message": "Approve?"},
            {"kind": "timer", "duration_seconds": 1},
            PredicateWait(operation="youtrack_issue_read", grant_id=self.selected.id, predicate="True",
                          interval_seconds=1, max_attempts=1),
            ExternalWait.model_validate({
                "trigger": {"provider": "github", "event": "pull_request",
                            "repository": "group/project", "repository_id": 5},
                "resource": "5:12",
            }),
        )
        limits = {"requests": 10, "pages": 10, "items": 10, "bytes": 10000, "seconds": 10}
        context = ContextRequirements.model_validate({
            "facets": [{"name": "issue", "operation": "youtrack_issue_read", "arguments": {"issue_id": "ABC-123"},
                        "required": True, "max_age_seconds": 10, "refresh": "input", "limits": limits}],
            "limits": limits, "native_input_bytes": 10000,
        })
        agent = AgentNode(id="agent", label="Agent", selection=ModelSelection(model="test"),
                          context=context, outcomes=("done",))
        for selected in (None, scope):
            self.assertTrue(compatible_issue_node(wait, selected))
            for other in other_waits:
                data = wait.model_dump(mode="json")
                data["wait"] = other.model_dump(mode="json") if hasattr(other, "model_dump") else other
                self.assertFalse(compatible_issue_node(WaitNode.model_validate(data), selected))
            self.assertFalse(compatible_issue_node(agent, selected))
            self.assertFalse(compatible_issue_node(workspace_child("workspace").nodes[0], selected))
            self.assertFalse(compatible_issue_node(subworkflow_node("child"), selected))
        deterministic = DeterministicNode(id="read", label="Read", operation="youtrack_issue_read",
                                          grant_id=self.selected.id, outcomes=("success",))
        self.assertFalse(compatible_issue_node(deterministic, None))
        self.assertTrue(compatible_issue_node(deterministic, scope))
        self.assertFalse(compatible_issue_node(deterministic.model_copy(update={"grant_id": self.other.id}), scope))

    async def test_new_publication_hides_the_superseded_weak_revision(self):
        from taskonaut.agent_graph_api import routes

        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model="test"),
                         tools=(), outcomes=("done",))

        async def two_revisions(graph_id, require):
            definition = AgentGraphDefinition(
                id=graph_id, name=graph_id, entry_node_id="agent", nodes=(node,),
                edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
            )
            await self.database.graphs.save(definition, 0, self.user)
            await self.database.graphs.publish(graph_id, 1, self.user)
            await self.database.graphs.save(definition.model_copy(update={"require_youtrack_issue": require}),
                                            2, self.user)
            await self.database.graphs.publish(graph_id, 3, self.user)

        await two_revisions("protected", True)
        await two_revisions("unchanged", False)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="historical", owner_id="actor", model="test", visibility="private", surface="web"))
        with self.assertRaises(HTTPException) as error:
            await self.database.submit(self.user, "historical", NewMessage(
                prompt="old revision", request_key="old",
                graph=GraphReference(id="protected", revision=1),
            ))
        self.assertEqual(error.exception.status_code, 422)
        for revision in (1, 2):
            child = SubworkflowNode(
                id="child", label="Child", graph_id="protected", revision=revision,
                terminal_maps={"end": SubworkflowTerminalMap(outcome="success")},
                outcomes=("done", "failed"), success_outcome="done", failure_outcome="failed",
            )
            parent_id = f"parent-{revision}"
            parent = AgentGraphDefinition(
                id=parent_id, name=parent_id, entry_node_id="child", nodes=(child,),
                edges=tuple(AgentEdge(id=outcome, source_node_id="child", on_outcome=outcome,
                                      target_node_id=None) for outcome in child.outcomes),
            )
            await self.database.graphs.save(parent, 0, self.user)
            if revision == 1:
                # Publishing must not create a pin whose exact target is gone.
                with self.assertRaises(HTTPException) as pin_error:
                    await self.database.graphs.publish(parent_id, 1, self.user)
                self.assertEqual(pin_error.exception.status_code, 422)
                self.assertIn("not available", pin_error.exception.detail.lower())
                self.assertIn("select an available revision", pin_error.exception.detail.lower())
                continue
            with self.assertRaises(HTTPException) as child_error:
                await self.database.graphs.publish(parent_id, 1, self.user)
            self.assertEqual(child_error.exception.status_code, 422)
            self.assertIn("issue-scoped graphs cannot be used as subworkflows", child_error.exception.detail.lower())
        async with self.database.sessions() as db:
            # The superseded head is refused, never repointed at revision 2.
            with self.assertRaises(HTTPException):
                await self.database.graphs.published(db, GraphReference(id="protected", revision=1))
            self.assertEqual((await self.database.graphs.available(
                db, GraphReference(id="protected", revision=2))).revision, 2)
            self.assertEqual((await self.database.graphs.available(
                db, GraphReference(id="unchanged", revision=2))).revision, 2)
            with self.assertRaises(HTTPException):
                await self.database.graphs.available(db, GraphReference(id="unchanged", revision=1))
        async def actor():
            return self.user

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=self.database), actor))
        async with self.httpx_client(transport=httpx.ASGITransport(app=app),
                                    base_url="https://taskonaut.example.test") as client:
            response = await client.get("/api/agent-graphs")
        self.assertEqual(response.status_code, 200)
        listed = {(item["graph"]["id"], item["graph"]["revision"]) for item in response.json()}
        self.assertNotIn(("protected", 1), listed)
        self.assertIn(("protected", 2), listed)
        self.assertNotIn(("unchanged", 1), listed)
        self.assertIn(("unchanged", 2), listed)
        self.assertEqual(self.requests, [])

    async def test_private_subworkflow_revisions_are_hidden_before_pin_resolution(self):
        owner = User(id="owner", username="owner", display_name="Owner", password="unused", role="admin")
        async with self.database.sessions.begin() as db:
            db.add(owner)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model="test"),
                         tools=(), outcomes=("done",))
        child = AgentGraphDefinition(
            id="private-child", name="Private", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
        )
        await self.database.graphs.save(child, 0, owner)
        await self.database.graphs.publish(child.id, 1, owner)
        await self.database.graphs.save(child, 2, owner)
        await self.database.graphs.publish(child.id, 3, owner)
        await self.database.graphs.change_access(
            child.id, GraphAccessUpdate(expected_version=4, owner_id=owner.id, visibility="private"), owner,
        )
        for revision in (1, 999):
            subworkflow = SubworkflowNode(
                id="child", label="Child", graph_id=child.id, revision=revision,
                terminal_maps={"end": SubworkflowTerminalMap(outcome="success")},
                outcomes=("done", "failed"), success_outcome="done", failure_outcome="failed",
            )
            parent = AgentGraphDefinition(
                id=f"private-parent-{revision}", name="Parent", entry_node_id="child", nodes=(subworkflow,),
                edges=tuple(AgentEdge(id=outcome, source_node_id="child", on_outcome=outcome,
                                      target_node_id=None) for outcome in subworkflow.outcomes),
            )
            await self.database.graphs.save(parent, 0, self.user)
            with self.assertRaises(HTTPException) as error:
                await self.database.graphs.publish(parent.id, 1, self.user)
            self.assertEqual(error.exception.status_code, 403)
            self.assertEqual(error.exception.detail, "This operation requires additional process permissions.")
