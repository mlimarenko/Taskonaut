"""The GitHub R&D graph validates through the publication gate and retains proof."""

import copy
import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from taskonaut.acceptance_contracts import ResearchFact, ResearchGap, ResearchReport, ResearchSource
from taskonaut.agent_graph_contracts import GraphPortable
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.github_rd_workflow import build_github_rd_workflow, portable_document
from taskonaut.models import User

EVIDENCE = ("a" * 64, "b" * 64, "c" * 64)
COVERAGE = ("alpha", "beta", "release-history")


def research_report(**updates):
    sources = (
        ResearchSource(
            id="readme-a",
            claimed_locator="https://github.com/example/alpha/blob/" + "1" * 40 + "/README.md",
            claimed_provenance="Alpha README at the pinned commit",
            evidence_index=0,
            evidence_object=EVIDENCE[0],
        ),
        ResearchSource(
            id="readme-b",
            claimed_locator="https://github.com/example/beta/blob/" + "2" * 40 + "/README.md",
            claimed_provenance="Beta README at the pinned commit",
            evidence_index=1,
            evidence_object=EVIDENCE[1],
        ),
        ResearchSource(
            id="release-a",
            claimed_locator="https://github.com/example/alpha/releases/tag/v2.4.0",
            claimed_provenance="Alpha release page for the latest tag",
            evidence_index=2,
            evidence_object=EVIDENCE[2],
        ),
        ResearchSource(
            id="docs-a",
            claimed_locator="https://github.com/example/alpha/wiki/retries",
            claimed_provenance="Alpha wiki page tabled for a second read",
            unavailable_reason="The provider returned a partial page before a rate limit.",
        ),
    )
    facts = (
        ResearchFact(
            statement="Alpha documents a synchronous client with a bounded retry policy.",
            source_ids=("readme-a",),
            coverage_items=("alpha",),
        ),
        ResearchFact(
            statement="Beta requires callers to supply their own connection pool.",
            source_ids=("readme-b",),
            coverage_items=("beta",),
        ),
        ResearchFact(
            statement="Alpha 2.4.0 is the latest release observed in the pinned window.",
            source_ids=("release-a",),
            coverage_items=("release-history",),
        ),
    )
    values = {
        "summary": "Both clients are maintained; Alpha adds retries, Beta leaves pooling to callers.",
        "sources": sources,
        "facts": facts,
        "hypotheses": (),
        "gaps": (),
        "limits": "Public repository pages only; no benchmark or runtime experiment ran.",
    }
    values.update(updates)
    return ResearchReport(**values)


class GithubRdWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.actor = User(
            id="editor", username="editor", display_name="Editor", password="unused", role="admin", enabled=True,
        )
        self.definition = build_github_rd_workflow("test")

    def graphs(self, model_request_limit):
        route = SimpleNamespace(alias="test", authority_identity="route", protocol="responses", decision_bound=None, authorize=lambda role: None)
        settings = SimpleNamespace(model_request_limit=model_request_limit, route_for=lambda alias: route)
        database = SimpleNamespace(settings=settings, sessions=lambda *args, **kwargs: None)
        return AgentGraphs(database)

    def test_validates_through_the_publication_gate(self):
        self.graphs(100).validate(self.definition, self.actor)

    def test_lowered_installation_model_ceiling_rejects_the_graph(self):
        graphs = self.graphs(self.definition.limits.model_steps - 1)
        with self.assertRaises(HTTPException) as raised:
            graphs.validate(self.definition, self.actor)
        self.assertEqual(raised.exception.status_code, 422)

    def test_every_outcome_has_exactly_one_edge(self):
        declared = [(node.id, outcome) for node in self.definition.nodes for outcome in node.outcomes]
        bound = [(edge.source_node_id, edge.on_outcome) for edge in self.definition.edges]
        self.assertEqual(sorted(declared), sorted(bound))
        self.assertEqual(len(declared), len(set(declared)))
        self.assertEqual(len(bound), len(set(bound)))

    def test_every_path_ends_at_the_report_or_an_explicit_blocker(self):
        terminal = [edge for edge in self.definition.edges if edge.target_node_id is None]
        self.assertTrue(terminal)
        for edge in terminal:
            self.assertTrue(
                edge.source_node_id == "report" or edge.on_outcome == "blocked",
                f"{edge.source_node_id}.{edge.on_outcome} must be an explicit blocker",
            )
        report = self.definition.node("report")
        self.assertEqual(
            {edge.on_outcome for edge in terminal if edge.source_node_id == "report"}, set(report.outcomes),
        )
        subsequent = {(edge.source_node_id, edge.on_outcome): edge.target_node_id for edge in self.definition.edges}
        self.assertEqual(subsequent[("frame", "planned")], "gather")
        self.assertEqual(subsequent[("gather", "collected")], "compare")
        self.assertEqual(subsequent[("compare", "compared")], "report")

    def test_reference_bindings_name_declared_outputs(self):
        nodes = {node.id: node for node in self.definition.nodes}
        for node in self.definition.nodes:
            for binding in node.inputs.values():
                if binding.kind != "reference":
                    continue
                self.assertNotEqual(binding.node_id, node.id)
                self.assertIn(binding.field, nodes[binding.node_id].outputs)
        self.assertEqual(
            set(nodes["gather"].inputs),
            {"question", "criteria", "coverage", "repositories"},
        )
        self.assertEqual(
            set(nodes["compare"].inputs),
            {"sources", "evidence", "search_metadata", "gaps", "criteria"},
        )

    def test_report_is_the_only_node_that_retains_and_submits(self):
        for name in ("save_artifact", "submit_acceptance_candidate"):
            owners = {
                node.id for node in self.definition.nodes
                if any(ref.kind == "builtin" and ref.name == name for ref in node.tools)
            }
            self.assertEqual(owners, {"report"}, name)

    def test_connector_tools_are_canonical_reads_only(self):
        from app.connectors import TOOLS

        operations = {
            ref.operation for node in self.definition.nodes for ref in node.tools if ref.kind == "connector"
        }
        self.assertTrue(operations)
        for operation in operations:
            self.assertIn(operation, TOOLS)
            self.assertFalse(TOOLS[operation].write, operation)
        reads = {name for name, descriptor in TOOLS.items() if not descriptor.write}
        self.assertLessEqual(operations, reads)

    def test_node_limits_narrow_graph_limits_and_deadline(self):
        self.assertEqual(self.definition.limits.deadline_seconds, 7200)
        for node in self.definition.nodes:
            self.assertLessEqual(node.limits.visits, self.definition.limits.visits)
            self.assertLessEqual(node.limits.inference_requests, self.definition.limits.inference_requests)
            self.assertLessEqual(node.limits.deadline_seconds, self.definition.limits.deadline_seconds)

    def test_portable_document_round_trips_and_refuses_tampering(self):
        document = portable_document("test")
        portable = GraphPortable.model_validate(document)
        self.assertEqual(portable.definition["id"], "github-rd")

        tampered = copy.deepcopy(document)
        tampered["definition"]["nodes"][0]["instructions"] += " Widened after authoring."
        with self.assertRaises(ValueError):
            GraphPortable.model_validate(tampered)

        wrong_digest = copy.deepcopy(document)
        wrong_digest["digest"] = "0" * 64
        with self.assertRaises(ValueError):
            GraphPortable.model_validate(wrong_digest)


class ResearchAcceptanceTests(unittest.TestCase):
    def test_available_facts_cover_every_required_item(self):
        report = research_report()
        self.assertEqual(report.required_materials(COVERAGE, EVIDENCE), set(EVIDENCE))

    def test_missing_coverage_item_is_refused(self):
        base = research_report()
        report = base.model_copy(update={"facts": base.facts[:2]})
        with self.assertRaises(ValueError):
            report.required_materials(COVERAGE, EVIDENCE)

    def test_gap_on_a_required_item_is_refused(self):
        base = research_report()
        report = base.model_copy(
            update={
                "facts": base.facts[:2],
                "gaps": (ResearchGap(reason="The release page stayed unreadable.", coverage_items=("release-history",)),),
            }
        )
        with self.assertRaises(ValueError):
            report.required_materials(COVERAGE, EVIDENCE)

    def test_fact_citing_an_unavailable_source_is_refused(self):
        with self.assertRaises(ValueError):
            research_report(
                facts=(
                    ResearchFact(
                        statement="Alpha exposes an undocumented retry hook.",
                        source_ids=("docs-a",),
                        coverage_items=("alpha",),
                    ),
                ),
            )

    def test_fact_citing_a_missing_source_id_is_refused(self):
        with self.assertRaises(ValueError):
            research_report(
                facts=(
                    ResearchFact(
                        statement="Beta ships a pooled transport.",
                        source_ids=("readme-z",),
                        coverage_items=("beta",),
                    ),
                ),
            )


if __name__ == "__main__":
    unittest.main()
