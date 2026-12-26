"""Saved deterministic review-job authority, without a dispatch capability."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.integrations.accounts import gitlab_connection
from taskonaut.agent_graph_contracts import (
    AgentEdge, AgentGraphDefinition, DeterministicNode, InputBinding, LiteralBinding, ReferenceBinding,
)
from taskonaut.integrations.review_job_admission import REVIEW_JOB_OPERATION, review_job_target, validate_saved_review_job
from taskonaut.product_connector_execution import CanonicalConnectorExecution

SHA = "a" * 40


def ref(node, field):
    return ReferenceBinding(node_id=node, field=field)


def fixture():
    literal = lambda value: LiteralBinding(value=value)
    project = DeterministicNode(id="project", label="Project", operation="gitlab_project", grant_id="grant",
                                inputs={"project_id": literal("7")}, outputs=("id", "default_branch"), outcomes=("success",))
    mr = DeterministicNode(id="mr", label="MR", operation="gitlab_merge_request", grant_id="grant",
                           inputs={"project_id": literal("7"), "iid": InputBinding(key="iid")},
                           outputs=("iid", "source_branch"), outcomes=("success",))
    branch = DeterministicNode(id="branch", label="Branch", operation="gitlab_repository_branch", grant_id="grant",
                               inputs={"project_id": literal("7"), "branch": ref("mr", "source_branch")},
                               outputs=("protected",), outcomes=("success",))
    job = DeterministicNode(id="job", label="Job", operation="gitlab_job", grant_id="grant",
                            inputs={"project_id": literal("7"), "job_id": InputBinding(key="job_id")},
                            outputs=("id", "pipeline_id", "ref", "sha"), outcomes=("success",))
    play = DeterministicNode(id="review", label="Review", operation=REVIEW_JOB_OPERATION, grant_id="grant",
                             inputs={"project_id": literal("7"), "job_name": literal("review"),
                                     "job_id": ref("job", "id"), "pipeline_id": ref("job", "pipeline_id"),
                                     "ref": ref("job", "ref"), "sha": ref("job", "sha"),
                                     "mr_iid": ref("mr", "iid"), "source_branch": ref("mr", "source_branch"),
                                     "default_branch": ref("project", "default_branch"),
                                     "protected": ref("branch", "protected")}, outcomes=("success",))
    nodes = (project, mr, branch, job, play)
    edges = tuple(AgentEdge(id=f"edge{i}", source_node_id=node.id, on_outcome="success",
                            target_node_id=nodes[i + 1].id if i + 1 < len(nodes) else None)
                  for i, node in enumerate(nodes))
    definition = AgentGraphDefinition(id="review", name="Review", entry_node_id="project", nodes=nodes, edges=edges)
    outputs = {
        "project": {"id": 7, "default_branch": "main"},
        "mr": {"iid": 4, "project_id": 7, "source_project_id": 7, "target_project_id": 7,
               "state": "opened", "source_branch": "feature", "sha": SHA,
               "head_pipeline": {"id": 9, "project_id": 7, "sha": SHA,
                                 "ref": "refs/merge-requests/4/head", "source": "merge_request_event",
                                 "status": "manual"}},
        "branch": {"name": "feature", "protected": False},
        "job": {"id": 12, "project_id": 7, "pipeline_id": 9, "name": "review",
                "status": "manual", "sha": SHA, "ref": "refs/merge-requests/4/head"},
    }
    return definition, play, outputs


class ReviewJobAdmissionTests(unittest.TestCase):
    def test_physical_job_target_ignores_credentials_and_endpoint_spelling(self):
        def connection(url, token):
            return gitlab_connection({"base_url": url, "token": token, "account_scope": "full"})

        first = connection("https://GIT.example/install/", "first")
        second = connection("https://git.example:443/install", "second")
        target = review_job_target(first, "7", 12)
        self.assertEqual(target, review_job_target(second, "7", 12))
        self.assertNotEqual(target, review_job_target(second, "8", 12))
        self.assertNotEqual(target, review_job_target(second, "7", 13))
        self.assertNotEqual(target, review_job_target(connection("https://other.example/install", "first"), "7", 12))

    def test_exact_saved_reads_admit_only_their_identity(self):
        definition, node, outputs = fixture()
        result = validate_saved_review_job(node, definition, outputs)
        self.assertEqual((result.project_id, result.job_id, result.pipeline_id, result.name,
                          result.ref, result.sha, result.mr_iid),
                         ("7", 12, 9, "review", "refs/merge-requests/4/head", SHA, 4))

    def test_untrusted_or_extra_node_inputs_are_refused(self):
        for field, binding in (
            ("project_id", InputBinding(key="project")), ("job_name", InputBinding(key="job_name")),
            ("job_id", InputBinding(key="job_id")), ("variables", LiteralBinding(value={"X": "Y"})),
        ):
            with self.subTest(field=field):
                definition, node, outputs = fixture()
                inputs = {**node.inputs, field: binding}
                altered = node.model_copy(update={"inputs": inputs})
                definition = definition.model_copy(update={"nodes": (*definition.nodes[:-1], altered)})
                with self.assertRaises(ValueError):
                    validate_saved_review_job(altered, definition, outputs)

    def test_mismatched_or_non_review_evidence_is_refused(self):
        cases = (
            ("project", "id", 8), ("project", "default_branch", "feature"),
            ("branch", "protected", True), ("branch", "name", "other"),
            ("job", "name", "other"), ("job", "status", "running"),
            ("job", "project_id", 8), ("job", "id", True), ("job", "pipeline_id", 10),
            ("job", "sha", "b" * 40), ("job", "ref", "main"),
            ("mr", "source_project_id", 8), ("mr", "state", "merged"),
        )
        for source, field, value in cases:
            with self.subTest(source=source, field=field):
                definition, node, outputs = fixture()
                outputs[source][field] = value
                with self.assertRaises(ValueError):
                    validate_saved_review_job(node, definition, outputs)
        for field, value in (("source", "push"), ("ref", "main"), ("id", 10)):
            with self.subTest(pipeline=field):
                definition, node, outputs = fixture()
                outputs["mr"]["head_pipeline"][field] = value
                with self.assertRaises(ValueError):
                    validate_saved_review_job(node, definition, outputs)

    def test_missing_and_forged_source_nodes_are_refused(self):
        definition, node, outputs = fixture()
        missing = copy.deepcopy(outputs)
        del missing["job"]
        with self.assertRaises(ValueError):
            validate_saved_review_job(node, definition, missing)
        fake = node.model_copy(update={"grant_id": "other"})
        with self.assertRaises(ValueError):
            validate_saved_review_job(fake, definition, outputs)
        altered_job = definition.nodes[3].model_copy(update={"operation": "gitlab_api_read"})
        altered = definition.model_copy(update={"nodes": (*definition.nodes[:3], altered_job, node)})
        with self.assertRaises(ValueError):
            validate_saved_review_job(node, altered, outputs)

    def test_play_operation_is_host_only(self):
        from app.integrations.gitlab import TOOLS
        from taskonaut.connector_effects import OPERATIONS
        from taskonaut.integrations.remediation_admission import requires_host_only

        self.assertIn(REVIEW_JOB_OPERATION, TOOLS)
        self.assertIn(REVIEW_JOB_OPERATION, OPERATIONS)
        self.assertTrue(requires_host_only(REVIEW_JOB_OPERATION))


class ReviewJobHostTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_visit_loads_saved_graph_and_settled_outputs(self):
        definition, node, outputs = fixture()

        class Session:
            async def __aenter__(self):
                return "db"

            async def __aexit__(self, *args):
                return False

        graphs = SimpleNamespace(authorize=AsyncMock(return_value=node),
                                 definition_for=AsyncMock(return_value=(None, definition, None)),
                                 previous_outputs=AsyncMock(return_value=outputs))
        database = SimpleNamespace(sessions=Session, graphs=graphs)
        executor = CanonicalConnectorExecution(SimpleNamespace(database=database))
        scope = SimpleNamespace(graph=SimpleNamespace(visit=3, invocation_id=None), turn_id="turn")
        grant = SimpleNamespace(id="grant", kind="gitlab", read_only=False)
        host = SimpleNamespace(call_id="visit_3")
        self.assertEqual((await executor._review_job_admission(scope, grant, host)).job_id, 12)
        graphs.authorize.assert_awaited_once_with("db", scope)
        graphs.previous_outputs.assert_awaited_once_with("db", scope.graph, definition)
        with self.assertRaises(PermissionError):
            await executor._review_job_admission(scope, grant, SimpleNamespace(call_id="wait_3_1"))
        with self.assertRaises(PermissionError):
            await executor._review_job_admission(scope, SimpleNamespace(id="other", kind="gitlab", read_only=False), host)
