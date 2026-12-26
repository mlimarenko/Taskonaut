"""Host-only remediation admission binds the manifest project and a saved read packet."""

import unittest
from types import SimpleNamespace

from test_gitlab_remediation_mr import PACKET

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DeterministicNode,
    LiteralBinding,
    ReferenceBinding,
)
from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation
from taskonaut.contracts import Grant, RunScope
from taskonaut.model_catalog import ModelSelection
from taskonaut.product_connector_execution import CanonicalConnectorExecution
from taskonaut.integrations.remediation_admission import (
    requires_host_only,
    validate_remediation_admission,
    validate_saved_remediation_source,
)

ARTIFACT = ".ci/reports/trivy/images/images/taskonaut-server/image.json"


class RemediationAdmissionTests(unittest.TestCase):
    def definition(self, *, project="68", findings=None, source_operation="gitlab_trivy_current_default_intake",
                   source_project="68", source_job="trivy:image", source_artifact=ARTIFACT,
                   source_grant="grant", include_findings=None, admit_outputs=("reservations",),
                   extra=None):
        source_inputs = {
            "project_id": LiteralBinding(value=source_project),
            "expected_job_name": LiteralBinding(value=source_job),
            "artifact_path": LiteralBinding(value=source_artifact),
        }
        if include_findings is not None:
            source_inputs["include_findings"] = LiteralBinding(value=include_findings)
        source = DeterministicNode(
            id="read", label="Read", operation=source_operation, grant_id=source_grant,
            inputs=source_inputs, outputs=("findings",), outcomes=("success",),
        )
        admit = DeterministicNode(
            id="admit", label="Admit", operation="gitlab_remediation_admit", grant_id="grant",
            inputs={
                "project_id": LiteralBinding(value=project),
                "findings": findings or ReferenceBinding(node_id="read", field="findings"),
            },
            outputs=admit_outputs, outcomes=("success",),
        )
        nodes = (source, admit) if extra is None else (source, admit, extra)
        admit_target = None if extra is None else extra.id
        edges = [
            AgentEdge(id="read-done", source_node_id="read", on_outcome="success",
                      target_node_id="admit"),
            AgentEdge(id="admit-done", source_node_id="admit", on_outcome="success",
                      target_node_id=admit_target),
        ]
        if extra is not None:
            edges.append(AgentEdge(id="extra-done", source_node_id=extra.id, on_outcome="success",
                                   target_node_id=None))
        return AgentGraphDefinition(id="remediation", name="Remediation", entry_node_id="read",
                                    nodes=nodes, edges=tuple(edges))

    def admit(self, definition):
        return next(node for node in definition.nodes if node.id == "admit")

    def test_exact_pilot_project_and_saved_read_reference_are_accepted(self):
        definition = self.definition()
        validate_remediation_admission(definition, self.admit(definition))

    def test_unknown_admission_output_is_refused(self):
        definition = self.definition(admit_outputs=("receipt",))
        with self.assertRaises(ValueError):
            validate_remediation_admission(definition, self.admit(definition))

    def test_other_project_literal_and_non_literal_project_are_refused(self):
        for project in ["69", 68, None]:
            with self.subTest(project=project):
                definition = self.definition(project=project)
                with self.assertRaises(ValueError):
                    validate_remediation_admission(definition, self.admit(definition))

    def test_findings_must_be_a_reference_not_model_text(self):
        definition = self.definition(findings=LiteralBinding(value=[{"package": "fixture"}]))
        with self.assertRaises(ValueError):
            validate_remediation_admission(definition, self.admit(definition))

    def test_old_historical_read_and_write_sources_are_refused(self):
        for operation in ["gitlab_trivy_intake", "gitlab_create_commit"]:
            with self.subTest(operation=operation):
                definition = self.definition(source_operation=operation)
                with self.assertRaises(ValueError):
                    validate_remediation_admission(definition, self.admit(definition))

    def test_source_must_be_the_exact_pilot_read(self):
        cases = [
            {"source_project": "69"},
            {"source_job": "trivy-images:images"},
            {"source_artifact": ".ci/reports/trivy/images/server/image.json"},
            {"source_grant": "other"},
            {"include_findings": False},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                definition = self.definition(**changes)
                with self.assertRaises(ValueError):
                    validate_remediation_admission(definition, self.admit(definition))

    def test_forbidden_raw_operation_in_the_same_graph_is_refused(self):
        for operation in ["gitlab_api_write", "gitlab_merge_merge_request", "gitlab_create_release",
                          "gitlab_create_commit", "gitlab_create_merge_request"]:
            with self.subTest(operation=operation):
                extra = DeterministicNode(id="raw", label="Raw", operation=operation, grant_id="grant",
                                         inputs={}, outputs=(), outcomes=("success",))
                definition = self.definition(extra=extra)
                with self.assertRaises(ValueError):
                    validate_remediation_admission(definition, self.admit(definition))

    def test_default_catalog_cannot_admit_extra_tools_in_remediation_graph(self):
        extra = AgentNode(
            id="plan", label="Plan", selection=ModelSelection(model="test"),
            connector_tools_default=True, outcomes=("success",),
        )
        definition = self.definition(extra=extra)
        with self.assertRaises(ValueError):
            validate_remediation_admission(definition, self.admit(definition))

    def test_runtime_rechecks_active_visit_and_saved_packet(self):
        definition = self.definition()
        admit = self.admit(definition)
        saved = PACKET
        findings = saved["findings"]
        outputs = {"read": saved}
        report = validate_saved_remediation_source(admit, definition, outputs, findings)
        self.assertEqual(report.saved_findings, findings)
        self.assertIsNone(report.sonar)
        for node, stored, presented in [
            (object(), outputs, findings),
            (admit, {}, findings),
            (admit, outputs, [{"package": "other"}]),
            (admit, outputs, saved),
        ]:
            with self.subTest(node=node, stored=stored), self.assertRaises(ValueError):
                validate_saved_remediation_source(node, definition, stored, presented)

    def test_host_only_predicate(self):
        self.assertTrue(requires_host_only("gitlab_remediation_admit"))
        self.assertFalse(requires_host_only("gitlab_create_commit"))
        self.assertFalse(requires_host_only("gitlab_trivy_current_default_intake"))

    def test_grant_can_allow_host_operation_without_listing_it_to_model(self):
        grant = Grant(id="grant", kind="gitlab", revision=1, credential="", read_only=False)
        policy = ConnectionPolicy(allowed_tools=["gitlab_remediation_admit", "gitlab_trivy_current_default_intake"])
        connection = SelectedConnection(grant, policy)
        self.assertTrue(policy.allows("gitlab_remediation_admit"))
        self.assertIsNone(admitted_catalog_operation(connection, "gitlab_remediation_admit"))
        self.assertIsNotNone(admitted_catalog_operation(connection, "gitlab_trivy_current_default_intake"))


class HostOnlyDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_dispatch_is_refused_before_provider_io(self):
        execution = object.__new__(CanonicalConnectorExecution)
        execution.connections = SimpleNamespace()
        scope = RunScope("session", "turn", "actor", "model")
        grant = Grant(id="grant", kind="gitlab", revision=1, credential="")
        with self.assertRaises(PermissionError):
            await execution.tool(
                scope, grant, "gitlab_remediation_admit",
                {"project_id": "68", "findings": [{"package": "fixture"}]}, ctx=object(),
            )


if __name__ == "__main__":
    unittest.main()
