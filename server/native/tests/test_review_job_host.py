"""Saved graph through host execution, real effect rows and synthetic GitLab."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import test_gitlab_account_authority
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select
from test_review_job_admission import SHA, fixture

from taskonaut.agent_graph_contracts import AgentEdge, NodeResult, persisted_content_digest
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.connector_effects import load_evidence
from taskonaut.models import Effect, Turn
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.integrations.review_job_admission import REVIEW_JOB_OPERATION, review_job_target
from taskonaut.target_claim_models import TargetClaim
from app.integrations.accounts import gitlab_connection


class ReviewJobHostIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        definition, _, self.saved_outputs = fixture()
        nodes = tuple(node.model_copy(update={"grant_id": self.grant.id}) for node in definition.nodes)
        nodes = (*nodes[:-1], nodes[-1].model_copy(update={"outcomes": ("success", "failure"),
                                                         "error_outcome": "failure"}))
        self.definition = definition.model_copy(update={"nodes": nodes, "edges": (
            *definition.edges, AgentEdge(id="retry", source_node_id="review", on_outcome="failure",
                                         target_node_id="review"),
        )})
        self.args = {"project_id": "7", "job_id": 12, "job_name": "review", "pipeline_id": 9,
                     "ref": "refs/merge-requests/4/head", "sha": SHA, "mr_iid": 4,
                     "source_branch": "feature", "default_branch": "main", "protected": False}
        graphs = self.database.graphs
        routes = graphs.route_pins(self.definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("fixture")
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id=self.definition.id, revision=1,
                                       revision_digest="a" * 64, manifest=self.definition.model_dump_json(),
                                       routes=routes, manifest_digest=graphs.manifest_digest(self.definition, routes),
                                       deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="review", visit=5, transitions=4, state="active"))
            for ordinal, source in enumerate(nodes[:4], 1):
                result = NodeResult(outcome="success", summary="Synthetic provider read",
                                    data=self.saved_outputs[source.id]).model_dump_json()
                db.add(AgentGraphVisit(turn_id="turn", ordinal=ordinal, node_id=source.id,
                                       output=self.database.security.seal(result),
                                       output_digest=persisted_content_digest(result)))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=5, node_id="review"))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)
        self.calls = []
        self.played = False
        self.lose_ack = False

        def job(status):
            return {"id": 12, "name": "review", "status": status, "ref": self.args["ref"],
                    "commit": {"id": SHA}, "pipeline": {"id": 9, "project_id": 7,
                    "ref": self.args["ref"], "sha": SHA},
                    "web_url": "https://git.example.test/installation/group/project/-/jobs/12"}

        def respond(request):
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            self.calls.append((request.method, request.url.path, request.content))
            path = request.url.path.removeprefix("/installation/api/v4")
            if request.method == "POST":
                self.played = True
                if self.lose_ack:
                    raise httpx.ReadTimeout("synthetic lost acknowledgement", request=request)
                return httpx.Response(200, json=job("pending"))
            if path == "/projects/7":
                return httpx.Response(200, json=self.saved_outputs["project"])
            if path == "/projects/7/merge_requests/4":
                return httpx.Response(200, json={**self.saved_outputs["mr"], "id": 40, "title": "review",
                                               "description": None, "updated_at": "2026-01-01T00:00:00Z"})
            if path == "/projects/7/repository/branches/feature":
                return httpx.Response(200, json={**self.saved_outputs["branch"], "commit": {"id": SHA}})
            if path == "/projects/7/pipelines/9":
                return httpx.Response(200, json=self.saved_outputs["mr"]["head_pipeline"])
            if path == "/projects/7/jobs/12":
                return httpx.Response(200, json=job("pending" if self.played else "manual"))
            raise AssertionError(path)

        original = httpx.AsyncClient
        client_patch = patch("app.integrations.gitlab.httpx.AsyncClient",
                             side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
        client_patch.start()
        self.addCleanup(client_patch.stop)

    def invocation(self, args):
        return HostInvocation(self.scope.root_run_id, f"visit_{self.scope.graph.visit}", "turn",
                              f"gitlab_{self.grant.id[:8]}_play_review_job", args)

    async def test_saved_host_visit_dispatches_and_retains_exact_evidence(self):
        result = await self.service.execution.tool(self.scope, self.grant, REVIEW_JOB_OPERATION, self.args,
                                                   host_invocation=self.invocation(self.args))
        self.assertEqual(result["attribution"], "own_acknowledgement")
        self.assertEqual([call for call in self.calls if call[0] == "POST"],
                         [("POST", "/installation/api/v4/projects/7/jobs/12/play", b"")])
        target = review_job_target(gitlab_connection(self.saved), "7", 12)
        async with self.database.sessions() as db:
            row = (await db.scalars(select(Effect))).one()
            evidence = load_evidence(self.database, row)
            claim = await db.get(TargetClaim, target)
        self.assertEqual((row.state, evidence.phase, claim.state), ("confirmed", "dispatch_claimed", "remediation_held"))
        self.assertEqual(evidence.dispatch.payload, {})
        self.assertEqual(evidence.dispatch.desired, {
            key: self.args[key] for key in ("project_id", "job_id", "pipeline_id", "job_name", "ref", "sha")
        })
        self.assertEqual((evidence.acknowledgement["id"], evidence.acknowledgement["pipeline_id"],
                          evidence.acknowledgement["project_id"], evidence.acknowledgement["name"],
                          evidence.acknowledgement["ref"], evidence.acknowledgement["sha"]),
                         (12, 9, 7, "review", self.args["ref"], SHA))
        self.assertEqual(evidence.readbacks[-1]["ref"], self.args["ref"])
        self.assertEqual(evidence.host_result, {"value": result})

    async def test_foreign_tuple_and_model_call_do_not_dispatch(self):
        foreign = {**self.args, "job_id": 13}
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(self.scope, self.grant, REVIEW_JOB_OPERATION, foreign,
                                              host_invocation=self.invocation(foreign))
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(self.scope, self.grant, REVIEW_JOB_OPERATION, self.args, ctx=object())
        self.assertEqual(self.calls, [])

    async def test_unknown_dispatch_followed_by_distinct_visit_never_reposts(self):
        self.lose_ack = True
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(self.scope, self.grant, REVIEW_JOB_OPERATION, self.args,
                                              host_invocation=self.invocation(self.args))
        async with self.database.sessions.begin() as db:
            row = (await db.scalars(select(Effect))).one()
            evidence = load_evidence(self.database, row)
            self.assertEqual((row.state, evidence.phase, evidence.observations[-1].outcome),
                             ("pending", "dispatch_claimed", "unknown"))
            visit = await db.get(AgentGraphVisit, ("turn", 5))
            result = NodeResult(outcome="failure", summary="Operation failed", error="unknown").model_dump_json()
            visit.output = self.database.security.seal(result)
            visit.output_digest = persisted_content_digest(result)
            run = await db.get(AgentGraphRun, "turn")
            run.visit = 6
            db.add(AgentGraphVisit(turn_id="turn", ordinal=6, node_id="review"))
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)
        self.played = False
        with self.assertRaises((ToolFailed, PermissionError)):
            await self.service.execution.tool(self.scope, self.grant, REVIEW_JOB_OPERATION, self.args,
                                              host_invocation=self.invocation(self.args))
        self.assertEqual(len([call for call in self.calls if call[0] == "POST"]), 1)
