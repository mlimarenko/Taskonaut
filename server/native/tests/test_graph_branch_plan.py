"""Branching, artifact handoff and the non-running plan check."""

import hashlib
import json
import unittest
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    GraphPortable,
    SubworkflowFanOut,
    WaitNode,
    persisted_content_digest,
)
from taskonaut.agent_graph_plan import readiness
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import User

LIMITS = {
    "visits": 32,
    "transitions": 32,
    "model_steps": 100,
    "inference_requests": 100,
    "tool_calls": 256,
    "deadline_seconds": 3600,
}


def node(node_id, outcomes):
    return {
        "id": node_id,
        "label": node_id.title(),
        "kind": "agent",
        "selection": {"model": "test", "effort": None},
        "instructions": "",
        "tools": [],
        "outcomes": outcomes,
        "inputs": {},
        "outputs": [],
        "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
    }


def graph(nodes, edges, entry="start", **extra):
    return {
        "id": "plan",
        "name": "Plan",
        "entry_node_id": entry,
        "nodes": nodes,
        "edges": edges,
        **extra,
        "limits": LIMITS,
        "allow_entry_override": False,
        "system_policy": "native-v1",
    }


def edge(edge_id, source, outcome, target):
    return {"id": edge_id, "source_node_id": source, "on_outcome": outcome, "target_node_id": target}


def branching_graph():
    """start.go fans out to two nodes; join waits for a real artifact and a completion."""
    return graph(
        [node("start", ["go", "stop", "code"]), node("left", ["done"]), node("right", ["done"]), node("join", ["done"])],
        [
            edge("go-left", "start", "go", "left"),
            edge("go-right", "start", "go", "right"),
            edge("stop-join", "start", "stop", "join"),
            edge("code-left", "start", "code", "left"),
            edge("code-join", "start", "code", "join"),
            edge("left-join", "left", "done", "join"),
            edge("right-join", "right", "done", "join"),
            edge("join-end", "join", "done", None),
        ],
        artifact_outputs=[
            {"id": "scope", "node_id": "left", "name": "scope.json", "type": "json"},
        ],
        needs=[
            {"node_id": "join", "source_node_id": "left", "artifact_ids": ["scope"]},
            {"node_id": "join", "source_node_id": "right", "artifact_ids": []},
        ],
    )


def fan_graph():
    """One selected outcome activates two targets; completion alone satisfies a need."""
    return graph(
        [node("start", ["fan"]), node("alpha", ["done"]), node("beta", ["done"])],
        [
            edge("fan-alpha", "start", "fan", "alpha"),
            edge("fan-beta", "start", "fan", "beta"),
            edge("alpha-end", "alpha", "done", None),
            edge("beta-end", "beta", "done", None),
        ],
        needs=[{"node_id": "beta", "source_node_id": "start", "artifact_ids": []}],
    )


def serial_cycle_graph():
    """A historical serial graph keeps one edge per outcome and may cycle."""
    return graph(
        [node("start", ["next"]), node("loop", ["next", "done"])],
        [
            edge("start-loop", "start", "next", "loop"),
            edge("loop-start", "loop", "next", "start"),
            edge("loop-end", "loop", "done", None),
        ],
    )


def historical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class PlanEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        def no_database_access(*args, **kwargs):
            raise AssertionError("Plan checking must not open a database transaction")

        self.route = InferenceRoute(alias="test", model="test", transport="litellm")
        self.settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: self.route)
        database = SimpleNamespace(settings=self.settings, sessions=no_database_access)
        database.graphs = AgentGraphs(database)
        self.actor = User(
            id="editor", username="editor", display_name="Editor", password="unused", role="admin", enabled=True
        )

        async def actor():
            return self.actor

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=database, settings=self.settings), actor))
        self.app = app
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def plan(self, definition, entry="start", outcomes=None):
        return await self.client.post(
            "/api/settings/agent-graphs/plan",
            json={"definition": definition, "entry_node_id": entry, "outcomes": outcomes or {}},
        )

    def rows(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return {row["node_id"]: row for row in response.json()["nodes"]}

    def assert_authoring_error(self, response, message):
        self.assertEqual(response.status_code, 422)
        error, = response.json()["detail"]
        self.assertEqual(error["loc"], ["body"])
        self.assertEqual(error["type"], "graph_authoring_rule")
        self.assertIn(message, error["msg"])

    async def test_selected_outcome_activates_targets_and_needs_wait(self):
        rows = self.rows(await self.plan(branching_graph()))
        self.assertEqual((rows["start"]["state"], rows["start"]["wave"]), ("planned", 1))
        self.assertEqual((rows["left"]["state"], rows["left"]["wave"]), ("planned", 2))
        self.assertEqual((rows["right"]["state"], rows["right"]["wave"]), ("planned", 2))
        self.assertEqual((rows["join"]["state"], rows["join"]["wave"]), ("planned", 3))
        # The transfer key is the declared artifact ID, never its name.
        self.assertEqual(rows["join"]["received"], [{"node_id": "left", "artifact_id": "scope", "name": "scope.json"}])
        self.assertEqual(rows["join"]["waits"], [])

    async def test_unselected_branch_is_skipped_and_dependency_blocks(self):
        rows = self.rows(await self.plan(branching_graph(), outcomes={"start": "stop"}))
        self.assertEqual(rows["left"]["state"], "skipped")
        self.assertEqual(rows["right"]["state"], "skipped")
        self.assertEqual(rows["join"]["state"], "blocked")
        self.assertIsNone(rows["join"]["wave"])
        self.assertIn("Needs artifacts from node 'Left': scope.json", rows["join"]["reason"])
        self.assertIn("waits for node 'Right' to complete", rows["join"]["reason"])
        self.assertEqual(rows["join"]["received"], [])
        self.assertEqual(
            rows["join"]["waits"],
            [
                {"source_node_id": "left", "artifact_ids": ["scope"]},
                {"source_node_id": "right", "artifact_ids": []},
            ],
        )
        # Structured waits carry IDs only; the UI resolves names from the definition.
        self.assertNotIn("scope.json", json.dumps(rows["join"]["waits"]))

    async def test_code_only_branch_waits_for_the_declared_file(self):
        definition = branching_graph()
        definition["artifact_outputs"].append(
            {"id": "issues", "node_id": "right", "name": "issues.json", "type": "json"}
        )
        definition["needs"] = [
            {"node_id": "join", "source_node_id": "left", "artifact_ids": ["scope"]},
            {"node_id": "join", "source_node_id": "right", "artifact_ids": ["issues"]},
        ]
        rows = self.rows(await self.plan(definition, outcomes={"start": "code"}))
        self.assertEqual((rows["left"]["state"], rows["left"]["wave"]), ("planned", 2))
        self.assertEqual(rows["right"]["state"], "skipped")
        self.assertEqual(rows["join"]["state"], "blocked")
        self.assertEqual(
            rows["join"]["waits"], [{"source_node_id": "right", "artifact_ids": ["issues"]}]
        )
        self.assertEqual(rows["left"]["waits"], [])

    async def test_entry_override_plans_that_node_first(self):
        rows = self.rows(await self.plan(branching_graph(), entry="join"))
        self.assertEqual((rows["join"]["state"], rows["join"]["wave"]), ("blocked", None))
        self.assertEqual(rows["start"]["state"], "skipped")

    async def test_completion_points_activate_every_target(self):
        rows = self.rows(await self.plan(fan_graph()))
        self.assertEqual((rows["alpha"]["state"], rows["alpha"]["wave"]), ("planned", 2))
        self.assertEqual((rows["beta"]["state"], rows["beta"]["wave"]), ("planned", 2))
        self.assertEqual(rows["beta"]["received"], [])

    async def test_plan_rejects_unknown_entry_outcome_and_node(self):
        unknown_entry = await self.plan(fan_graph(), entry="missing")
        self.assert_authoring_error(unknown_entry, "unknown node 'missing'")
        unknown_outcome = await self.plan(fan_graph(), outcomes={"start": "absent"})
        self.assert_authoring_error(unknown_outcome, "has no outcome 'absent'")
        unknown_node = await self.plan(fan_graph(), outcomes={"absent": "done"})
        self.assert_authoring_error(unknown_node, "unknown nodes: absent")

    async def test_historical_cycle_loads_but_plan_reports_the_cycle(self):
        historical = serial_cycle_graph()
        digest = historical_digest(historical)
        self.assertEqual(persisted_content_digest(json.dumps(historical)), digest)
        GraphPortable.model_validate({"definition": historical, "digest": digest})
        AgentGraphDefinition.model_validate(historical)
        self.assertNotIn("artifact_outputs", historical)
        self.assertNotIn("needs", historical)

        response = await self.plan(historical)
        self.assert_authoring_error(response, "Graph contains a cycle: 'start' -> 'loop' -> 'start'")

    async def test_plan_checks_the_actor_model_role_and_reuses_validation_fences(self):
        # Authoring is not administrator-only; the model route still decides
        # which role may plan, and its permission error stays a 403.
        self.route = InferenceRoute(
            alias="test", model="test", transport="litellm", roles=("admin",),
        )
        self.actor.role = "member"
        denied_role = await self.plan(fan_graph())
        self.assertEqual(denied_role.status_code, 403)
        self.assertIn("not permitted for this role", denied_role.json()["detail"])
        self.actor.role = "admin"
        self.assertEqual((await self.plan(fan_graph())).status_code, 200)

        def refuse(alias):
            def authorize(role):
                raise PermissionError("no route")

            return SimpleNamespace(authorize=authorize)

        self.settings.route_for = refuse
        denied = await self.plan(fan_graph())
        self.assertEqual(denied.status_code, 403)
        self.assertIn("no route", denied.json()["detail"])

    async def test_pinned_deferred_read_reports_missing_search_tools(self):
        definition = graph([node("start", ["done"])], [edge("end", "start", "done", None)])
        definition["nodes"][0]["tools"] = [
            {"kind": "connector", "operation": "youtrack_issue_read", "grant_id": "grant-read", "required": True},
        ]
        rows = self.rows(await self.plan(definition))
        # The hint is advisory: the node keeps its other tools and stays planned.
        self.assertEqual(rows["start"]["state"], "planned")
        self.assertEqual(rows["start"]["tool_gaps"], [
            {"operation": "youtrack_issue_read", "requires": "search_tools"},
        ])

    async def test_search_tools_and_directly_mounted_tools_need_no_gap(self):
        corrected = graph([node("start", ["done"])], [edge("end", "start", "done", None)])
        corrected["nodes"][0]["tools"] = [
            {"kind": "builtin", "name": "search_tools"},
            {"kind": "connector", "operation": "youtrack_issue_read", "grant_id": "grant-read"},
        ]
        rows = self.rows(await self.plan(corrected))
        self.assertEqual(rows["start"]["tool_gaps"], [])

        direct = graph([node("start", ["done"])], [edge("end", "start", "done", None)])
        direct["nodes"][0]["tools"] = [
            {"kind": "connector", "operation": "piping_mcp", "grant_id": "grant-piping"},
            {"kind": "connector", "operation": "ironrag_mcp", "grant_id": "grant-ironrag", "mcp_tools": ["read"]},
            {"kind": "builtin", "name": "shell"},
        ]
        rows = self.rows(await self.plan(direct))
        self.assertEqual(rows["start"]["tool_gaps"], [])

    async def test_deterministic_operation_has_no_tool_gap(self):
        definition = graph(
            [node("start", ["go"]), {
                "id": "fetch", "label": "Fetch", "kind": "deterministic", "operation": "youtrack_issue_read",
                "grant_id": "grant-read", "outcomes": ["success"], "success_outcome": "success",
                "inputs": {}, "outputs": [],
                "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
            }],
            [edge("go-fetch", "start", "go", "fetch"), edge("fetch-end", "fetch", "success", None)],
        )
        rows = self.rows(await self.plan(definition))
        self.assertEqual(rows["fetch"]["tool_gaps"], [])

    def test_plan_operation_id_is_stable_for_the_frontend(self):
        schema = self.app.openapi()
        operation = schema["paths"]["/api/settings/agent-graphs/plan"]["post"]
        self.assertEqual(operation["operationId"], "previewAgentGraphPlan")
        self.assertIn("waits", schema["components"]["schemas"]["GraphPlanNode"]["properties"])
        self.assertIn("tool_gaps", schema["components"]["schemas"]["GraphPlanNode"]["properties"])
        wait = schema["components"]["schemas"]["GraphPlanWait"]["properties"]
        self.assertEqual(sorted(wait), ["artifact_ids", "source_node_id"])
        gap = schema["components"]["schemas"]["GraphPlanToolGap"]["properties"]
        self.assertEqual(sorted(gap), ["operation", "requires"])


class BranchingContractTests(unittest.TestCase):
    def test_exclusive_sources_are_distinct_declared_outputs_of_other_serial_nodes(self):
        left = {"node_id": "left", "field": "source_sha"}
        right = {"node_id": "right", "field": "sha"}
        binding = {"kind": "exclusive_reference", "sources": [left, right]}
        definition = graph(
            [node("start", ["create", "reuse"]), node("left", ["done"]) | {"outputs": ["source_sha"]},
             node("right", ["done"]) | {"outputs": ["sha"]}, node("join", ["done"]) | {"inputs": {"head": binding}}],
            [edge("create", "start", "create", "left"), edge("reuse", "start", "reuse", "right"),
             edge("created", "left", "done", "join"), edge("reused", "right", "done", "join"),
             edge("finish", "join", "done", None)],
        )
        parsed = AgentGraphDefinition.model_validate(definition)
        self.assertEqual(AgentGraphDefinition.model_validate_json(parsed.model_dump_json()), parsed)
        with self.assertRaises(ValueError):
            SubworkflowFanOut(items=binding, item_key="item")
        with self.assertRaisesRegex(ValueError, "Only predicate waits"):
            WaitNode(
                id="pause", label="Pause", inputs={"head": binding}, reason="Wait", timeout_seconds=5,
                wait={"kind": "timer", "duration_seconds": 1}, outcomes=("satisfied", "timeout", "unavailable"),
                limits=parsed.nodes[0].limits,
            )
        with self.assertRaisesRegex(ValueError, "serial consumer"):
            AgentGraphDefinition.model_validate(definition | {
                "artifact_outputs": [{"id": "memo", "node_id": "start", "name": "memo.md", "type": "file"}],
            })
        for sources, error in (
            ([left], "at least 2"),
            ([left, left], "distinct source nodes"),
            ([left, right | {"node_id": "absent"}], "unknown node"),
            ([left, right | {"node_id": "join"}], "own output"),
            ([left, right | {"field": "source_sha"}], "undeclared output field"),
        ):
            with self.subTest(sources=sources), self.assertRaisesRegex(ValueError, error):
                binding["sources"] = sources
                AgentGraphDefinition.model_validate(definition)

    def test_end_and_targets_cannot_share_one_outcome(self):
        mixed = graph(
            [node("start", ["go"]), node("next", ["done"])],
            [edge("target", "start", "go", "next"), edge("end", "start", "go", None)],
        )
        with self.assertRaisesRegex(ValueError, "must not mix an explicit end"):
            AgentGraphDefinition.model_validate(mixed)

    def test_one_outcome_cannot_repeat_a_target(self):
        repeated = graph(
            [node("start", ["go"]), node("next", ["done"])],
            [edge("first", "start", "go", "next"), edge("second", "start", "go", "next")],
        )
        with self.assertRaisesRegex(ValueError, "same target node twice"):
            AgentGraphDefinition.model_validate(repeated)

    def test_branching_cycle_is_refused_with_its_path(self):
        cyclic = graph(
            [node("start", ["go"]), node("left", ["done"]), node("right", ["done"])],
            [
                edge("go-left", "start", "go", "left"),
                edge("go-right", "start", "go", "right"),
                edge("left-start", "left", "done", "start"),
                edge("right-end", "right", "done", None),
            ],
        )
        with self.assertRaisesRegex(ValueError, "must be acyclic: 'start' -> 'left' -> 'start'"):
            AgentGraphDefinition.model_validate(cyclic)

    def test_need_cycle_is_refused(self):
        cyclic = graph(
            [node("start", ["go", "stop"]), node("worker", ["done"])],
            [
                edge("go-worker", "start", "go", "worker"),
                edge("stop-end", "start", "stop", None),
                edge("worker-end", "worker", "done", None),
            ],
            needs=[{"node_id": "start", "source_node_id": "worker", "artifact_ids": []}],
        )
        with self.assertRaisesRegex(ValueError, "must be acyclic: 'start' -> 'worker' -> 'start'"):
            AgentGraphDefinition.model_validate(cyclic)

    def test_declaring_an_output_makes_a_serial_cycle_ineligible_for_dag_execution(self):
        definition = serial_cycle_graph()
        self.assertFalse(AgentGraphDefinition.model_validate(definition).uses_dag)
        definition["artifact_outputs"] = [{"id": "memo", "node_id": "start", "name": "memo.md", "type": "file"}]
        with self.assertRaisesRegex(ValueError, "must be acyclic: 'start' -> 'loop' -> 'start'"):
            AgentGraphDefinition.model_validate(definition)

    def test_artifacts_and_needs_must_name_declared_owners(self):
        unknown_owner = fan_graph()
        unknown_owner["artifact_outputs"] = [{"id": "value", "node_id": "absent", "name": "value.json", "type": "json"}]
        with self.assertRaisesRegex(ValueError, "unknown node 'absent'"):
            AgentGraphDefinition.model_validate(unknown_owner)

        wrong_type = fan_graph()
        wrong_type["artifact_outputs"] = [{"id": "value", "node_id": "alpha", "name": "value.bin", "type": "binary"}]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(wrong_type)

        wrong_source = branching_graph()
        wrong_source["needs"] = [{"node_id": "join", "source_node_id": "right", "artifact_ids": ["scope"]}]
        with self.assertRaisesRegex(ValueError, "is not declared by source node 'right'"):
            AgentGraphDefinition.model_validate(wrong_source)

    def test_every_outcome_keeps_at_least_one_edge(self):
        dropped = graph([node("start", ["go", "stop"])], [edge("go-end", "start", "go", None)])
        with self.assertRaisesRegex(ValueError, "Every declared outcome needs at least one edge: start.stop"):
            AgentGraphDefinition.model_validate(dropped)


class ReadinessTests(unittest.TestCase):
    def need(self, source, *artifact_ids):
        return SimpleNamespace(source_node_id=source, artifact_ids=artifact_ids)

    def test_completed_source_with_declared_artifacts_is_ready(self):
        state = readiness([self.need("left", "scope")], completed={"left"}, artifacts={"scope": "artifact-1"})
        self.assertEqual((state.state, state.waits), ("ready", ()))

    def test_missing_artifact_waits_with_its_declaration_id(self):
        state = readiness([self.need("left", "scope")], completed={"left"}, artifacts={})
        self.assertEqual(state.state, "wait")
        self.assertEqual((state.waits[0].source_node_id, state.waits[0].artifact_ids), ("left", ("scope",)))

    def test_artifact_name_never_resolves_a_handoff(self):
        state = readiness(
            [self.need("left", "scope")], completed={"left"}, artifacts={"scope.json": "artifact-1"}
        )
        self.assertEqual(state.state, "wait")

    def test_empty_ids_wait_for_source_completion_only(self):
        waiting = readiness([self.need("left")], completed=set(), artifacts={})
        self.assertEqual((waiting.state, waiting.waits[0].artifact_ids), ("wait", ()))
        ready = readiness([self.need("left")], completed={"left"}, artifacts={})
        self.assertEqual(ready.state, "ready")
