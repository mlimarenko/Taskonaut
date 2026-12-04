"""The universal default workflow keeps every result type on one contract."""

import unittest
from types import SimpleNamespace

from app.connectors import TOOLS as CANONICAL_TOOLS

from taskonaut.agent_graph_contracts import AgentNode, BuiltinToolName, ConnectorToolRef
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.default_workflow import (
    DEFAULT_WORKFLOW_ID,
    build_default_workflow,
)
from taskonaut.models import User

RESULT_TYPES = ("answer", "research", "source", "runtime", "blocked")
BRANCH_OUTCOMES = {
    "answer": ("answered", "blocked"),
    "research": ("reported", "blocked"),
    "source": ("changed", "no_change", "blocked"),
    "runtime": ("applied", "blocked"),
}


class _Route:
    alias = "primary"
    model = "primary"
    transport = "litellm"
    account = None
    label = None
    provider = None
    protocol = "responses"
    decision_bound = None

    def authorize(self, role: str) -> None:
        if role not in {"admin", "member"}:
            raise PermissionError("role is not permitted")


def _graphs(model_request_limit: int = 100) -> AgentGraphs:
    settings = SimpleNamespace(model_request_limit=model_request_limit, route_for=lambda _alias: _Route())
    return AgentGraphs(SimpleNamespace(settings=settings))


def _admin() -> User:
    return User(
        id="admin", username="admin", display_name="Administrator",
        password="unused", role="admin", enabled=True,
    )


class DefaultWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.definition = build_default_workflow("primary")
        self.nodes = {node.id: node for node in self.definition.nodes}

    def test_one_entry_routes_every_supported_result_type(self):
        self.assertEqual(self.definition.id, DEFAULT_WORKFLOW_ID)
        self.assertEqual(self.definition.entry_node_id, "triage")
        triage = self.nodes["triage"]
        self.assertEqual(set(triage.outcomes), set(RESULT_TYPES))

        by_outcome = {
            (edge.source_node_id, edge.on_outcome): edge.target_node_id
            for edge in self.definition.edges
        }
        self.assertIsNone(by_outcome[("triage", "blocked")])
        for result_type in ("answer", "research", "source", "runtime"):
            self.assertEqual(by_outcome[("triage", result_type)], result_type)

    def test_every_branch_is_terminal_and_can_report_a_blocker(self):
        for node_id, outcomes in BRANCH_OUTCOMES.items():
            node = self.nodes[node_id]
            self.assertEqual(node.outcomes, outcomes)
            edges = {
                edge.on_outcome: edge.target_node_id
                for edge in self.definition.edges
                if edge.source_node_id == node_id
            }
            self.assertEqual(set(edges), set(outcomes))
            self.assertTrue(all(target is None for target in edges.values()))
            self.assertIn("blocked", outcomes)

    def test_entry_node_has_no_read_or_execution_tool(self):
        triage = self.nodes["triage"]
        names = {
            tool.name for tool in triage.tools if getattr(tool, "kind", None) == "builtin"
        }
        for forbidden in (
            "shell", "write_file", "edit_file", "read_file", "browser_open",
            "browser_action", "submit_acceptance_candidate",
        ):
            self.assertNotIn(forbidden, names)
        self.assertIn("ask_user_question", names)

    def test_answer_branch_is_read_only(self):
        answer = self.nodes["answer"]
        names = {
            tool.name for tool in answer.tools if getattr(tool, "kind", None) == "builtin"
        }
        self.assertIn("read_file", names)
        for forbidden in ("shell", "write_file", "edit_file", "browser_action", "submit_acceptance_candidate"):
            self.assertNotIn(forbidden, names)

    def test_research_branch_has_no_mutation_tool(self):
        research = self.nodes["research"]
        names = {
            tool.name for tool in research.tools if getattr(tool, "kind", None) == "builtin"
        }
        for forbidden in ("shell", "write_file", "edit_file", "browser_action", "update_task_status"):
            self.assertNotIn(forbidden, names)
        self.assertIn("browser_read", names)
        self.assertIn("submit_acceptance_candidate", names)

    def test_read_branches_admit_the_gitlab_read_catalog(self):
        """Answer and research are default-all, so a selected GitLab connection
        contributes its whole read catalog, and every required operation is a read.

        The read-only fence against mutations is proven on the real admission
        planner in ``test_connector_admission_contract``; a default-all node may
        not also declare a narrower explicit connector subset.
        """
        required = {
            "gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree",
            "gitlab_repository_file", "gitlab_pipelines", "gitlab_pipeline",
            "gitlab_pipeline_jobs", "gitlab_job", "gitlab_job_logs",
        }
        self.assertFalse(required - set(CANONICAL_TOOLS), required - set(CANONICAL_TOOLS))
        for operation in required:
            descriptor = CANONICAL_TOOLS[operation]
            self.assertEqual(descriptor.provider, "gitlab", operation)
            self.assertEqual(descriptor.effect, "read", operation)
        for branch in ("answer", "research"):
            with self.subTest(branch=branch):
                node = self.nodes[branch]
                self.assertTrue(node.connector_tools_default, branch)
                self.assertFalse(
                    [tool for tool in node.tools if isinstance(tool, ConnectorToolRef)], branch,
                )

    def test_source_and_runtime_branches_expose_the_same_bounded_authority(self):
        source = self.nodes["source"]
        runtime = self.nodes["runtime"]
        self.assertEqual(source.tools, runtime.tools)
        names = {
            tool.name for tool in source.tools if getattr(tool, "kind", None) == "builtin"
        }
        for required in ("shell", "write_file", "edit_file", "submit_acceptance_candidate"):
            self.assertIn(required, names)
        self.assertNotIn("browser_open", names)

    def test_every_tool_and_model_is_already_canonical(self):
        builtin_names = set(BuiltinToolName.__args__)
        for node in self.definition.nodes:
            self.assertIsInstance(node, AgentNode)
            self.assertEqual(node.selection.model, "primary")
            seen = set()
            for tool in node.tools:
                identity = tool.model_dump_json()
                self.assertNotIn(identity, seen)
                seen.add(identity)
                if tool.kind == "builtin":
                    self.assertIn(tool.name, builtin_names)
                else:
                    self.assertIsInstance(tool, ConnectorToolRef)
                    self.assertIn(tool.operation, CANONICAL_TOOLS)

    def test_branch_models_are_installation_choices_not_new_authority(self):
        definition = build_default_workflow(
            "router", source_model="coder", research_model="reader", runtime_model="operator",
        )
        nodes = {node.id: node for node in definition.nodes}
        self.assertEqual(nodes["triage"].selection.model, "router")
        self.assertEqual(nodes["research"].selection.model, "reader")
        self.assertEqual(nodes["source"].selection.model, "coder")
        self.assertEqual(nodes["runtime"].selection.model, "operator")
        self.assertEqual(
            [(edge.source_node_id, edge.on_outcome, edge.target_node_id) for edge in definition.edges],
            [(edge.source_node_id, edge.on_outcome, edge.target_node_id) for edge in self.definition.edges],
        )

    def test_node_limits_only_narrow_the_graph_limits(self):
        graph = self.definition.limits
        for node in self.definition.nodes:
            self.assertLessEqual(node.limits.visits, graph.visits)
            self.assertLessEqual(node.limits.inference_requests, graph.inference_requests)
            self.assertLessEqual(node.limits.deadline_seconds, graph.deadline_seconds)

    def test_publication_validation_accepts_the_default_template(self):
        _graphs().validate(self.definition, _admin())

    def test_publication_validation_refuses_a_wider_model_budget(self):
        definition = build_default_workflow("primary")
        wider = definition.model_copy(update={
            "limits": definition.limits.model_copy(update={"model_steps": 101}),
        })
        with self.assertRaises(Exception) as caught:
            _graphs(model_request_limit=100).validate(wider, _admin())
        self.assertIn("model steps", str(caught.exception))

    def test_deadline_parameter_stays_inside_the_branch_contract(self):
        definition = build_default_workflow("primary", deadline_seconds=600)
        self.assertEqual(definition.limits.deadline_seconds, 600)
        for node in definition.nodes:
            self.assertLessEqual(node.limits.deadline_seconds, 600)
        with self.assertRaises(ValueError):
            build_default_workflow("primary", deadline_seconds=60)


if __name__ == "__main__":
    unittest.main()
