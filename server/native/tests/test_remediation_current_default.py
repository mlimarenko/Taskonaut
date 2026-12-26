"""Exercise saved finding admission and publication through native graph visits."""

import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import test_gitlab_account_authority
import test_sonarqube_project_read as sonar_fixture
from app.integrations.remediation import (
    COMMIT_OPERATION,
    MERGE_REQUEST_OPERATION,
    PILOT_ARTIFACT_PATH,
    PILOT_JOB_NAME,
    PILOT_PROJECT,
    PILOT_PROJECT_PATH,
    PILOT_SONAR_PROJECT,
    destination_identity,
    finding_identity,
    remediation_branch,
)
from fastapi import HTTPException
from native.tests.asyncio_debug import configure_loop_debug
from native.tests.connection_instances import catalog_grants, connect, seed_instance
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    DeterministicNode,
    GraphReference,
    LiteralBinding,
    ReferenceBinding,
)
from taskonaut.contracts import NewMessage
from taskonaut.models import Session, Turn
from taskonaut.target_claim_models import TargetClaim

BASE = "a" * 40
COMMIT = "e" * 40
PROJECT = "68"
PIPELINE = 71
JOB = 293268
GRAPH = "remediation-once"
PUBLISHER = "remediation-publish"
FILE_PATH = "fixture-review.txt"
FILE_CONTENT = "Harmless synthetic note.\n"


def trivy_report(*, name: str, digest: str) -> dict:
    """One synthetic Trivy image report for the exact pilot project."""
    return {
        "SchemaVersion": 2,
        "ArtifactName": name,
        "Metadata": {"RepoDigests": [f"{name}@sha256:{digest}"]},
        "Trivy": {"Server": {"VulnerabilityDB": {
            "UpdatedAt": (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "NextUpdate": (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }}},
        "Results": [{
            "Target": "debian 12",
            "Class": "os-pkgs",
            "Type": "debian",
            "Vulnerabilities": [{
                "VulnerabilityID": "CVE-2099-0001",
                "PkgName": "example-lib",
                "InstalledVersion": "1.0.0",
                "FixedVersion": "1.0.1",
                "Severity": "HIGH",
            }],
        }],
    }


def job() -> dict:
    return {
        "id": JOB, "name": PILOT_JOB_NAME, "status": "failed", "allow_failure": True,
        "tag": False, "ref": "develop", "commit": {"id": BASE},
        "pipeline": {"id": PIPELINE, "project_id": int(PROJECT), "sha": BASE, "ref": "develop"},
    }


class RemediationAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        configure_loop_debug()
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        # The source account is the writable mock the canonical fixture enrolls:
        # the Trivy read and the host-only admission use this one grant.
        self.assertFalse(self.grant.read_only)
        self.artifact = self.report_bytes(name="taskonaut-server", digest="b" * 64)
        self.calls = []
        self.head = BASE
        self.served_project = int(PROJECT)
        self.commit = None
        self.mr = None
        self.lost_ack = None
        identity = {"project_id": PROJECT, "project_path": PILOT_PROJECT_PATH, "artifact_path": PILOT_ARTIFACT_PATH}
        destination = destination_identity(self.grant.policy["product"]["base_url"], identity)
        self.finding = finding_identity(destination, identity, {
            "advisory_id": "CVE-2099-0001", "package": "example-lib", "installed_version": "1.0.0",
        })
        self.branch = remediation_branch(self.finding)
        original = self.original_client

        def respond(request):
            self.calls.append((request.method, request.url.path))
            self.assertEqual(request.url.host, "git.example.test")
            self.assertTrue(request.headers.get("PRIVATE-TOKEN") == self.credential)
            path = request.url.path.removeprefix(f"/installation/api/v4/projects/{PROJECT}")
            if request.method != "GET":
                return self.mutate(request, path)
            if not path:
                return httpx.Response(200, json={
                    "id": self.served_project, "path_with_namespace": PILOT_PROJECT_PATH,
                    "default_branch": "develop",
                })
            if path == "/repository/branches/develop":
                return httpx.Response(200, json={"name": "develop", "protected": True, "commit": {"id": self.head}})
            if path == f"/repository/branches/{self.branch}":
                return (httpx.Response(404) if self.commit is None else httpx.Response(
                    200, json={"name": self.branch, "protected": False, "commit": {"id": COMMIT}},
                ))
            if path == f"/repository/commits/{BASE}":
                return httpx.Response(200, json={"id": BASE})
            if path == f"/repository/commits/{COMMIT}" and self.commit is not None:
                return httpx.Response(200, json=self.commit)
            if path == f"/repository/files/{FILE_PATH}":
                if request.url.params["ref"] == BASE:
                    return httpx.Response(404)
                self.assertEqual(request.url.params["ref"], COMMIT)
                self.assertIsNotNone(self.commit)
                return httpx.Response(200, json={
                    "file_path": FILE_PATH, "content_sha256": hashlib.sha256(FILE_CONTENT.encode()).hexdigest(),
                })
            if path == "/merge_requests":
                self.assertEqual(request.url.params["source_branch"], self.branch)
                return httpx.Response(200, json=[self.mr] if self.mr is not None else [], headers={"x-next-page": ""})
            if path == "/merge_requests/1" and self.mr is not None:
                return httpx.Response(200, json=self.mr)
            if path == f"/pipelines/{PIPELINE}":
                return httpx.Response(200, json={
                    "id": PIPELINE, "project_id": int(PROJECT), "sha": BASE,
                    "ref": "develop", "status": "success",
                })
            if path == f"/pipelines/{PIPELINE}/jobs":
                return httpx.Response(200, json=[job()], headers={"x-next-page": ""})
            if path == f"/jobs/{JOB}/artifacts/" + PILOT_ARTIFACT_PATH:
                return httpx.Response(200, content=self.artifact)
            raise AssertionError(f"Unexpected synthetic GitLab path: {path}")

        transport = httpx.MockTransport(respond)
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.publish_once()

    def mutate(self, request, path):
        body = json.loads(request.content)
        self.assertEqual(request.method, "POST")
        if path == "/repository/commits":
            self.assertIsNone(self.commit)
            self.assertEqual((body["branch"], body["start_sha"], body["force"]), (self.branch, BASE, False))
            self.assertEqual(body["actions"], [{"action": "create", "file_path": FILE_PATH, "content": FILE_CONTENT}])
            self.commit = result = {"id": COMMIT, "parent_ids": [BASE], "message": body["commit_message"]}
        elif path == "/merge_requests":
            self.assertIsNone(self.mr)
            self.assertIsNotNone(self.commit)
            self.assertEqual((body["source_branch"], body["target_branch"]), (self.branch, "develop"))
            self.mr = result = {
                **body, "id": 1000, "iid": 1, "project_id": int(PROJECT), "source_project_id": int(PROJECT),
                "target_project_id": int(PROJECT), "sha": COMMIT, "state": "opened", "updated_at": "2026-12-03T00:00:00Z",
            }
        else:
            self.fail(f"Unexpected synthetic GitLab mutation: {request.method} {path}")
        if self.lost_ack == path:
            raise httpx.ReadTimeout("Synthetic lost acknowledgement", request=request)
        return httpx.Response(201, json=result)

    @property
    def writes(self):
        return [path for method, path in self.calls if method != "GET"]

    @staticmethod
    def report_bytes(*, name: str, digest: str) -> bytes:
        return json.dumps(trivy_report(name=name, digest=digest)).encode()

    async def publish_once(self, *, admit_outputs=("reservations", "status"), graph_id=GRAPH, patch_inputs=None):
        read = DeterministicNode(
            id="read", label="Read", operation="gitlab_trivy_current_default_intake",
            grant_id=self.grant.id, outputs=("findings",), outcomes=("success",),
            inputs={
                "project_id": LiteralBinding(value=PILOT_PROJECT),
                "pipeline_id": LiteralBinding(value=PIPELINE),
                "job_id": LiteralBinding(value=JOB),
                "expected_job_name": LiteralBinding(value=PILOT_JOB_NAME),
                "artifact_path": LiteralBinding(value=PILOT_ARTIFACT_PATH),
                "include_findings": LiteralBinding(value=True),
            },
        )
        admit = DeterministicNode(
            id="admit", label="Admit", operation="gitlab_remediation_admit",
            grant_id=self.grant.id, outputs=admit_outputs, outcomes=("success",),
            inputs={
                "project_id": LiteralBinding(value=PILOT_PROJECT),
                "findings": ReferenceBinding(node_id="read", field="findings"),
            },
        )
        nodes = [read, admit]
        if patch_inputs is not None:
            nodes.extend((
                DeterministicNode(
                    id="commit", label="Commit", operation=COMMIT_OPERATION, grant_id=self.grant.id,
                    inputs={key: LiteralBinding(value=value) for key, value in patch_inputs.items()},
                    outputs=("id", "branch", "start_sha", "project_id"), outcomes=("success",),
                ),
                DeterministicNode(
                    id="review", label="Review", operation=MERGE_REQUEST_OPERATION, grant_id=self.grant.id,
                    inputs={"title": LiteralBinding(value="Review synthetic finding"),
                            "description": LiteralBinding(value="Check this fixture change.")},
                    outputs=("iid", "source_sha"), outcomes=("success",),
                ),
            ))
        definition = AgentGraphDefinition(
            id=graph_id, name="Remediation once", entry_node_id="read", nodes=tuple(nodes),
            edges=tuple(AgentEdge(id=f"{node.id}-done", source_node_id=node.id, on_outcome="success",
                                  target_node_id=nodes[index + 1].id if index + 1 < len(nodes) else None)
                        for index, node in enumerate(nodes)),
        )
        self.assertEqual({node.grant_id for node in definition.nodes}, {self.grant.id})
        await self.database.graphs.save(definition, 0, self.user)
        await self.database.graphs.publish(definition.id, 1, self.user)

    async def submit_and_prepare(self, key: str, graph_id: str):
        async with self.database.sessions.begin() as db:
            db.add(Session(id=key, owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, key, NewMessage(
            prompt="Reserve the saved remediation finding", request_key=key,
            connections=[self.grant.id], graph=GraphReference(id=graph_id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            current = await db.get(Turn, turn.id)
            current.status = "starting"
            session = await db.get(Session, key)
            session.active_turn, session.status = turn.id, "queued"
        return await self.database.prepare(turn.id)

    async def binding(self, scope):
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, scope.turn_id)
        return replace(scope, graph=binding)

    async def execute(self, scope, *, recover=False):
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            operation = self.database.graphs.recover_deterministic if recover else self.database.graphs.execute_deterministic
            return await operation(scope, scope.turn_id)

    async def complete(self, scope, output):
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.turn_id)).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        return await self.database.graphs.complete(scope, output, conversation, objects)

    async def run_admitted_visits(self, key: str, graph_id=GRAPH):
        prepared = await self.submit_and_prepare(key, graph_id)
        self.assertEqual([(grant.id, grant.read_only) for grant in prepared.scope.grants],
                         [(self.grant.id, False)])
        read = await self.execute(prepared.scope)
        self.assertEqual(read.outcome, "success")
        self.assertEqual(len(read.data["findings"]), 1)
        self.assertFalse(await self.complete(prepared.scope, read))
        admitted_scope = await self.binding(prepared.scope)
        self.assertEqual((admitted_scope.graph.node_id, admitted_scope.graph.visit), ("admit", 2))
        admitted = await self.execute(admitted_scope)
        self.assertEqual(admitted.outcome, "success")
        self.assertEqual(await self.complete(admitted_scope, admitted), graph_id == GRAPH)
        return await self.binding(admitted_scope), admitted.data

    async def test_unknown_admit_output_is_refused_before_any_claim(self):
        with self.assertRaises(HTTPException) as caught:
            await self.publish_once(admit_outputs=("receipt",), graph_id="remediation-invalid")
        self.assertIn("canonical result fields", str(caught.exception.detail))
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(TargetClaim))), [])

    async def test_admission_reserves_one_saved_finding_for_changed_image_report(self):
        first_scope, first = await self.run_admitted_visits("remediation-first")
        self.assertEqual(first["status"], "reserved")
        self.assertEqual([row["status"] for row in first["reservations"]], ["reserved"])
        self.assertEqual(len(first["reservations"]), 1)
        reservation = first["reservations"][0]
        self.assertTrue(reservation["target"].startswith("grant:gitlab/"))
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(TargetClaim)))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].target, rows[0].state, rows[0].epoch),
                         (reservation["target"], "remediation_held", 1))
        self.assertEqual((rows[0].intent, rows[0].turn_id),
                         ("gitlab_remediation_admit", first_scope.turn_id))
        # The same package version and advisory in another image name, digest and
        # artifact bytes keep the finding key; no second native claim appears.
        self.artifact = self.report_bytes(
            name="registry.example.test/taskonaut-server:v2", digest="d" * 64)
        second_scope, second = await self.run_admitted_visits("remediation-second")
        self.assertNotEqual(second_scope.turn_id, first_scope.turn_id)
        self.assertEqual(second["status"], "already_reserved")
        self.assertEqual([row["status"] for row in second["reservations"]],
                         ["already_reserved"])
        self.assertEqual([row["target"] for row in second["reservations"]],
                         [reservation["target"]])
        artifact_path = f"/installation/api/v4/projects/{PROJECT}/jobs/{JOB}/artifacts/" + PILOT_ARTIFACT_PATH
        self.assertEqual([path for _, path in self.calls].count(artifact_path), 2)
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(TargetClaim)))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].target, rows[0].state),
                         (reservation["target"], "remediation_held"))

    def approved_patch(self):
        return {
            "finding_key": self.finding,
            "commit_message": "test: propose synthetic note",
            "actions": [{"action": "create", "file_path": FILE_PATH, "content": FILE_CONTENT}],
        }

    async def begin_publication(self):
        await self.publish_once(graph_id=PUBLISHER, patch_inputs=self.approved_patch())
        scope, result = await self.run_admitted_visits("first-publication", PUBLISHER)
        self.assertEqual(result["status"], "reserved")
        return scope

    async def save_commit(self, scope):
        commit = await self.execute(scope)
        self.assertEqual((commit.data["id"], commit.data["branch"], commit.data["start_sha"]), (COMMIT, self.branch, BASE))
        recovered = await self.execute(scope, recover=True)
        self.assertEqual(recovered, commit)
        self.assertFalse(await self.complete(scope, commit))
        return await self.binding(scope)

    async def test_publisher_creates_one_review_mr_from_its_own_commit(self):
        scope = await self.begin_publication()
        review_scope = await self.save_commit(scope)
        result = await self.execute(review_scope)
        self.assertEqual((result.data["iid"], result.data["source_sha"]), (1, COMMIT))
        self.assertEqual(await self.execute(review_scope, recover=True), result)
        self.assertTrue(await self.complete(review_scope, result))
        repeated, reservation = await self.run_admitted_visits("repeat-publication", PUBLISHER)
        self.assertEqual(reservation["status"], "already_reserved")
        with self.assertRaises(PermissionError):
            await self.execute(repeated)
        self.assertEqual(self.writes, [
            f"/installation/api/v4/projects/{PROJECT}/repository/commits",
            f"/installation/api/v4/projects/{PROJECT}/merge_requests",
        ])
        self.assertEqual(self.head, BASE)

    async def test_changed_default_blocks_commit_before_any_write(self):
        scope = await self.begin_publication()
        self.head = "f" * 40
        with self.assertRaisesRegex(RuntimeError, "Operation failed"):
            await self.execute(scope)
        self.assertEqual(self.writes, [])

    async def test_changed_default_blocks_mr_after_confirmed_commit(self):
        scope = await self.begin_publication()
        review_scope = await self.save_commit(scope)
        self.head = "f" * 40
        with self.assertRaisesRegex(RuntimeError, "Operation failed"):
            await self.execute(review_scope)
        self.assertEqual(self.writes, [f"/installation/api/v4/projects/{PROJECT}/repository/commits"])

    async def test_foreign_project_is_refused_without_writes(self):
        scope = await self.begin_publication()
        self.served_project += 1
        with self.assertRaisesRegex(RuntimeError, "Operation failed"):
            await self.execute(scope)
        self.assertEqual(self.writes, [])

    async def test_unrelated_patch_action_is_refused_at_publication(self):
        invalid = self.approved_patch()
        invalid["actions"] = [{"action": "rename-branch", "file_path": FILE_PATH}]
        with self.assertRaises(HTTPException) as caught:
            await self.publish_once(graph_id=PUBLISHER, patch_inputs=invalid)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(self.writes, [])

    async def test_unrelated_finding_does_not_consume_a_reservation(self):
        wrong = {**self.approved_patch(), "finding_key": "f" * 64}
        await self.publish_once(graph_id=PUBLISHER, patch_inputs=wrong)
        with self.assertRaisesRegex(PermissionError, "approved finding was not present"):
            await self.run_admitted_visits("unrelated-finding", PUBLISHER)
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(TargetClaim))), [])
        self.assertEqual(self.writes, [])

    async def test_uncertain_commit_is_not_replayed_or_used_to_open_an_mr(self):
        scope = await self.begin_publication()
        self.lost_ack = "/repository/commits"
        with self.assertRaisesRegex(RuntimeError, "Operation failed"):
            await self.execute(scope)
        self.assertIsNotNone(self.commit)
        with self.assertRaises(ToolFailed):
            await self.execute(scope, recover=True)
        repeated, reservation = await self.run_admitted_visits("repeat-unknown", PUBLISHER)
        self.assertEqual(reservation["status"], "already_reserved")
        with self.assertRaises(PermissionError):
            await self.execute(repeated)
        self.assertEqual(self.writes, [f"/installation/api/v4/projects/{PROJECT}/repository/commits"])

    async def test_uncertain_mr_is_not_resent_after_provider_creates_it(self):
        scope = await self.begin_publication()
        review_scope = await self.save_commit(scope)
        self.lost_ack = "/merge_requests"
        with self.assertRaisesRegex(RuntimeError, "Operation failed"):
            await self.execute(review_scope)
        self.assertIsNotNone(self.mr)
        with self.assertRaises(ToolFailed):
            await self.execute(review_scope, recover=True)
        repeated, reservation = await self.run_admitted_visits("repeat-unknown-mr", PUBLISHER)
        self.assertEqual(reservation["status"], "already_reserved")
        with self.assertRaises(PermissionError):
            await self.execute(repeated)
        self.assertEqual(self.writes, [
            f"/installation/api/v4/projects/{PROJECT}/repository/commits",
            f"/installation/api/v4/projects/{PROJECT}/merge_requests",
        ])


class SonarRemediationGraphTests(unittest.IsolatedAsyncioTestCase):
    binding = RemediationAdmissionTests.binding
    execute = RemediationAdmissionTests.execute
    complete = RemediationAdmissionTests.complete
    save_commit = RemediationAdmissionTests.save_commit
    writes = RemediationAdmissionTests.writes

    async def asyncSetUp(self):
        configure_loop_debug()
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        sonar = seed_instance(self.store, "sonarqube", sonar_fixture.INSTANCE, "Sonar")
        connect(self.store, self.service.security, sonar, sonar_fixture.CREDENTIALS, "Sonar", read_only=True)
        self.sonar_grant, = await catalog_grants(self.service, "actor", sonar)
        self.assertTrue(self.sonar_grant.read_only)
        self.calls, self.head, self.served_project = [], BASE, int(PROJECT)
        self.commit, self.mr, self.analysis = None, None, "AYanalysis1"
        self.file = "server/app/example.py"
        self.content = "value = 'reviewed'\n"
        self.last_commit_id = BASE
        self.issue = "AYissue1"
        self.issue_line = 10
        self.issue_rule = "python:S1192"
        packet = {"project_id": PROJECT, "project_path": PILOT_PROJECT_PATH, "sonar_project": PILOT_SONAR_PROJECT}
        destination = destination_identity(self.grant.policy["product"]["base_url"], packet)
        self.finding = finding_identity(destination, packet, {"key": self.issue})
        self.branch = remediation_branch(self.finding)
        self.link = f"https://sonar.example.test/project/issues?id={PILOT_SONAR_PROJECT}&issues={self.issue}"

        def respond(request):
            self.calls.append((request.method, request.url.path))
            if request.url.host == "sonar.example.test":
                self.assertEqual(request.method, "GET")
                path = request.url.path
                if path == "/api/components/show":
                    body = sonar_fixture.findings_component(PILOT_SONAR_PROJECT)
                elif path == "/api/project_branches/list":
                    body = sonar_fixture.branch_inventory("develop", is_main=True)
                elif path == "/api/project_analyses/search":
                    body = sonar_fixture.analysis_body(BASE, self.analysis, branch="develop")
                elif path == "/api/issues/search":
                    self.assertEqual(request.url.params["issues"], self.issue)
                    body = sonar_fixture.finding_page([sonar_fixture.issue_row(
                        project=PILOT_SONAR_PROJECT, component=f"{PILOT_SONAR_PROJECT}:{self.file}",
                        kind="CODE_SMELL", rule=self.issue_rule, key=self.issue, line=self.issue_line,
                    )])
                else:
                    self.fail(f"Unexpected Sonar path {path}")
                return httpx.Response(200, json=body)
            self.assertEqual(request.url.host, "git.example.test")
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            path = request.url.path.removeprefix(f"/installation/api/v4/projects/{PROJECT}")
            if request.method != "GET":
                body = json.loads(request.content)
                self.assertEqual(request.method, "POST")
                if path == "/repository/commits":
                    self.assertIsNone(self.commit)
                    self.assertEqual((body["branch"], body["start_sha"], body["force"]), (self.branch, BASE, False))
                    self.assertEqual(body["actions"], [{"action": "update", "file_path": self.file, "content": self.content,
                                                        "last_commit_id": self.last_commit_id}])
                    self.commit = {"id": COMMIT, "parent_ids": [BASE], "message": body["commit_message"]}
                    return httpx.Response(201, json=self.commit)
                if path == "/merge_requests":
                    self.assertIsNone(self.mr)
                    self.assertEqual((body["source_branch"], body["target_branch"]), (self.branch, "develop"))
                    self.assertEqual(body["description"], f"Check this proposal.\n\nSonarQube finding: {self.link}")
                    self.mr = {**body, "id": 1000, "iid": 1, "project_id": int(PROJECT),
                               "source_project_id": int(PROJECT), "target_project_id": int(PROJECT),
                               "sha": COMMIT, "state": "opened", "updated_at": "2026-12-03T00:00:00Z"}
                    return httpx.Response(201, json=self.mr)
                self.fail(f"Unexpected GitLab mutation {path}")
            if not path:
                body = {"id": self.served_project, "path_with_namespace": PILOT_PROJECT_PATH, "default_branch": "develop"}
            elif path == "/repository/branches/develop":
                body = {"name": "develop", "protected": True, "commit": {"id": self.head}}
            elif path == f"/repository/branches/{self.branch}":
                if self.commit is None:
                    return httpx.Response(404)
                body = {"name": self.branch, "protected": False, "commit": {"id": COMMIT}}
            elif path == f"/repository/commits/{BASE}":
                body = {"id": BASE}
            elif path == f"/repository/commits/{COMMIT}" and self.commit:
                body = self.commit
            elif path == f"/repository/files/{self.file}":
                body = {"file_path": self.file, "last_commit_id": self.last_commit_id,
                        "content_sha256": hashlib.sha256(self.content.encode()).hexdigest()}
            elif path == "/merge_requests":
                return httpx.Response(200, json=[self.mr] if self.mr else [], headers={"x-next-page": ""})
            elif path == "/merge_requests/1" and self.mr:
                body = self.mr
            else:
                self.fail(f"Unexpected GitLab path {path}")
            return httpx.Response(200, json=body)

        transport = httpx.MockTransport(respond)
        patcher = patch("app.integrations.gitlab.httpx.AsyncClient", side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def publish_graph(self):
        read = DeterministicNode(id="read", label="Read", operation="sonarqube_project_findings",
            grant_id=self.sonar_grant.id, outputs=("findings",), outcomes=("success",), inputs={
                key: LiteralBinding(value=value) for key, value in {
                    "project_key": PILOT_SONAR_PROJECT, "branch": "develop", "revision": BASE,
                    "issue_key": self.issue,
                }.items()})
        admit = DeterministicNode(id="admit", label="Admit", operation="gitlab_remediation_admit",
            grant_id=self.grant.id, outputs=("reservations", "status"), outcomes=("success",), inputs={
                "project_id": LiteralBinding(value=PILOT_PROJECT),
                "findings": ReferenceBinding(node_id="read", field="findings")})
        commit = DeterministicNode(id="commit", label="Commit", operation=COMMIT_OPERATION,
            grant_id=self.grant.id, outputs=("id", "branch", "start_sha", "project_id"), outcomes=("success",),
            inputs={key: LiteralBinding(value=value) for key, value in {
                "finding_key": self.finding, "commit_message": "test: review finding",
                "actions": [{"action": "update", "file_path": self.file, "content": self.content,
                             "last_commit_id": self.last_commit_id}],
            }.items()})
        review = DeterministicNode(id="review", label="Review", operation=MERGE_REQUEST_OPERATION,
            grant_id=self.grant.id, outputs=("iid", "source_sha"), outcomes=("success",),
            inputs={"title": LiteralBinding(value="Review finding"), "description": LiteralBinding(value="Check this proposal.")})
        nodes = (read, admit, commit, review)
        graph = AgentGraphDefinition(id=PUBLISHER, name="Sonar remediation", entry_node_id="read", nodes=nodes,
            edges=tuple(AgentEdge(id=f"{node.id}-done", source_node_id=node.id, on_outcome="success",
                target_node_id=nodes[i + 1].id if i + 1 < len(nodes) else None) for i, node in enumerate(nodes)))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)

    async def admit(self, key):
        async with self.database.sessions.begin() as db:
            db.add(Session(id=key, owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, key, NewMessage(prompt="Review", request_key=key,
            connections=[self.sonar_grant.id, self.grant.id], graph=GraphReference(id=PUBLISHER, revision=1)))
        async with self.database.sessions.begin() as db:
            current = await db.get(Turn, turn.id)
            current.status = "starting"
            session = await db.get(Session, key)
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        self.assertEqual({(g.id, g.read_only) for g in prepared.scope.grants},
                         {(self.sonar_grant.id, True), (self.grant.id, False)})
        read = await self.execute(prepared.scope)
        self.assertEqual(len(read.data["findings"]), 1)
        await self.complete(prepared.scope, read)
        scope = await self.binding(prepared.scope)
        result = await self.execute(scope)
        await self.complete(scope, result)
        return await self.binding(scope), result.data

    async def test_one_publication_and_recovery(self):
        await self.publish_graph()
        scope, result = await self.admit("sonar-first")
        self.assertEqual(result["status"], "reserved")
        self.assertEqual([r["finding_key"] for r in result["reservations"]], [self.finding])
        review = await self.save_commit(scope)
        output = await self.execute(review)
        self.assertEqual((output.data["iid"], output.data["source_sha"]), (1, COMMIT))
        self.assertEqual(await self.execute(review, recover=True), output)
        self.assertTrue(await self.complete(review, output))
        repeated, reservation = await self.admit("sonar-repeat")
        self.assertEqual(reservation["status"], "already_reserved")
        with self.assertRaises(PermissionError):
            await self.execute(repeated)
        async with self.database.sessions() as db:
            claims = list(await db.scalars(select(TargetClaim).where(
                TargetClaim.state == "remediation_held")))
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].target, f"grant:gitlab/{self.finding}")
        self.assertEqual(self.writes, [f"/installation/api/v4/projects/{PROJECT}/repository/commits",
                                       f"/installation/api/v4/projects/{PROJECT}/merge_requests"])

    async def assert_drift_blocks(self, drift):
        await self.publish_graph()
        scope, result = await self.admit(f"sonar-{drift}")
        self.assertEqual(result["status"], "reserved")
        if drift == "analysis":
            self.analysis = "AYanalysis2"
        elif drift == "head":
            self.head = "f" * 40
        else:
            self.served_project += 1
        with self.assertRaises((RuntimeError, PermissionError)):
            await self.execute(scope)
        self.assertEqual(self.writes, [])

    async def test_moved_analysis_blocks_writes(self):
        await self.assert_drift_blocks("analysis")

    async def test_changed_head_blocks_writes(self):
        await self.assert_drift_blocks("head")

    async def test_changed_project_blocks_writes(self):
        await self.assert_drift_blocks("project")

    async def test_changed_analysis_after_commit_blocks_merge_request(self):
        await self.publish_graph()
        scope, _ = await self.admit("sonar-review-drift")
        review = await self.save_commit(scope)
        self.analysis = "AYanalysis2"
        with self.assertRaises((RuntimeError, PermissionError)):
            await self.execute(review)
        self.assertEqual(self.writes, [f"/installation/api/v4/projects/{PROJECT}/repository/commits"])


if __name__ == "__main__":
    unittest.main()
