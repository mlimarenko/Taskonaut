"""Typed launch parameters stay bounded data and preserve historical documents."""

import copy
import json
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import TypeAdapter, ValidationError
from test_graph_historical_integrity import BASE_GRAPH, OLD_GRAPH

from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    GraphBinding,
    GraphParameter,
    GraphParameterRefusal,
    GraphPortable,
    GraphReference,
    InputBinding,
    LaunchParameters,
    merge_launch_parameter_inputs,
    parameters_for_entry,
    persisted_content_digest,
    resolve_launch_parameters,
)
from taskonaut.agent_graph_predicates import PredicateMissing
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import RunScope


def graph(parameters, inputs=None, entries=None) -> AgentGraphDefinition:
    value = copy.deepcopy(BASE_GRAPH)
    value["parameters"] = parameters
    value["nodes"][0]["inputs"] = dict(inputs or {})
    if entries is not None:
        value["entries"] = entries
    return AgentGraphDefinition.model_validate(value)


def input_binding(key: str) -> dict[str, str]:
    return {"kind": "input", "key": key}


def chain_graph(parameters) -> AgentGraphDefinition:
    """A serial start → middle → end chain with distinct input bindings."""
    nodes = []
    for node_id in ("start", "middle", "end"):
        nodes.append({
            **copy.deepcopy(BASE_GRAPH["nodes"][0]),
            "id": node_id,
            "label": node_id.title(),
            "inputs": {},
            "outputs": [],
        })
    value = {
        **copy.deepcopy(BASE_GRAPH),
        "id": "chain",
        "name": "Chain",
        "entry_node_id": "start",
        "nodes": nodes,
        "edges": [
            {"id": "start-middle", "source_node_id": "start", "on_outcome": "done", "target_node_id": "middle"},
            {"id": "middle-end", "source_node_id": "middle", "on_outcome": "done", "target_node_id": "end"},
            {"id": "end-done", "source_node_id": "end", "on_outcome": "done", "target_node_id": None},
        ],
        "parameters": parameters,
        "entries": [],
        "artifact_outputs": [],
        "needs": [],
    }
    return AgentGraphDefinition.model_validate(value)


def parameter(key: str, type_: str, **values) -> dict:
    return {"key": key, "label": key.title(), "type": type_, **values}


class LaunchParameterContractTests(unittest.TestCase):
    def test_required_blank_text_is_refused_unless_authored(self):
        required = graph([parameter("ticket", "string", required=True)])
        for value in ("", "   ", "\t\n"):
            with self.assertRaises(GraphParameterRefusal, msg=repr(value)):
                resolve_launch_parameters(required, {"ticket": value})

        optional = graph([parameter("note", "string")])
        self.assertEqual(resolve_launch_parameters(optional, {"note": ""}), {"note": ""})

        authored_default = graph([parameter("note", "string", required=True, default="")])
        self.assertEqual(resolve_launch_parameters(authored_default, {}), {"note": ""})
        self.assertEqual(resolve_launch_parameters(authored_default, {"note": "   "}), {"note": "   "})

        authored_choice = graph([parameter("ticket", "string", required=True, choices=["", "  "])])
        self.assertEqual(resolve_launch_parameters(authored_choice, {"ticket": "  "}), {"ticket": "  "})

    def test_defaults_keep_false_zero_and_empty_string_as_data(self):
        definition = graph([
            parameter("flag", "boolean", default=False),
            parameter("count", "integer", default=0),
            parameter("note", "string", default=""),
        ])

        self.assertEqual(resolve_launch_parameters(definition, {}), {
            "flag": False, "count": 0, "note": "",
        })
        self.assertEqual(resolve_launch_parameters(definition, {"flag": True, "count": 7}), {
            "flag": True, "count": 7, "note": "",
        })

    def test_values_are_not_evaluated_or_interpolated(self):
        definition = graph([parameter("note", "string", default="{{secret}} ${HOME}")])

        self.assertEqual(resolve_launch_parameters(definition, {}), {"note": "{{secret}} ${HOME}"})
        self.assertEqual(resolve_launch_parameters(definition, {"note": "{{other}} ${PATH}"}), {
            "note": "{{other}} ${PATH}",
        })

    def test_equivalent_key_order_is_canonical_but_values_stay_distinct(self):
        adapter = TypeAdapter(LaunchParameters)
        ordered = adapter.validate_python({"zeta": False, "alpha": 0})
        self.assertEqual(list(ordered), ["alpha", "zeta"])
        self.assertEqual(ordered, {"alpha": 0, "zeta": False})
        self.assertEqual(adapter.validate_python({"alpha": 0, "zeta": False}), ordered)
        with self.assertRaises(ValidationError):
            adapter.validate_python({"Bad": 1})
        with self.assertRaises(ValidationError):
            adapter.validate_python({f"key{i}": i for i in range(33)})

        definition = graph([
            parameter("flag", "boolean", default=False),
            parameter("count", "integer", default=0),
            parameter("note", "string"),
        ])
        resolved = resolve_launch_parameters(definition, {})
        self.assertEqual(list(resolved), ["count", "flag"])
        self.assertEqual(resolved, {"count": 0, "flag": False})
        self.assertNotIn("note", resolved)

    def test_unknown_missing_and_malformed_values_are_refused(self):
        definition = graph([
            parameter("who", "string", required=True),
            parameter("flag", "boolean"),
            parameter("count", "integer"),
        ])

        for supplied in (
            {"unknown": "value"},
            {},
            {"who": "user", "flag": 1},
            {"who": "user", "flag": True, "count": False},
            {"who": "user", "count": 1.5},
            {"who": None},
        ):
            with self.assertRaises(GraphParameterRefusal, msg=repr(supplied)):
                resolve_launch_parameters(definition, supplied)

    def test_choices_are_typed_unique_and_bound_defaults(self):
        definition = graph([
            parameter("size", "integer", choices=[1, 2], default=1),
            parameter("mode", "string", choices=["safe", "fast"]),
        ])

        self.assertEqual(resolve_launch_parameters(definition, {"mode": "fast"}), {
            "size": 1, "mode": "fast",
        })
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(definition, {"mode": "other"})
        with self.assertRaises(ValidationError):
            GraphParameter.model_validate(parameter("size", "integer", choices=[1, True]))
        with self.assertRaises(ValidationError):
            GraphParameter.model_validate(parameter("size", "integer", choices=[1, 1]))
        with self.assertRaises(ValidationError):
            GraphParameter.model_validate(parameter("size", "integer", default=3, choices=[1, 2]))

    def test_required_defaults_resolve_but_absence_without_one_is_refused(self):
        definition = graph([
            parameter("flag", "boolean", required=True, default=False),
            parameter("count", "integer", required=True, default=0),
            parameter("note", "string", required=True, default=""),
        ])
        self.assertEqual(resolve_launch_parameters(definition, {}), {
            "flag": False, "count": 0, "note": "",
        })

        required_only = graph([parameter("who", "string", required=True)])
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(required_only, {})

    def test_bounds_refuse_large_values_and_invisible_keys(self):
        definition = graph([parameter("count", "integer", default=0)])
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(definition, {"count": 9_007_199_254_740_992})
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(definition, {"count": -9_007_199_254_740_992})

        self.assertFalse(resolve_launch_parameters(definition, {"count": -9_007_199_254_740_991})["count"] == 0)
        with self.assertRaises(ValidationError):
            GraphParameter.model_validate(parameter("Bad Key", "string"))
        with self.assertRaises(ValidationError):
            GraphParameter.model_validate(parameter("x" * 65, "string"))

    def test_reserved_keys_cannot_name_prompt_or_authority(self):
        for key in (
            "prompt", "graph_outputs", "stdin", "taskonaut_rework",
            "credential", "api_key", "authority", "actor_id", "approval", "permission",
        ):
            with self.assertRaises(ValidationError, msg=key):
                GraphParameter.model_validate(parameter(key, "string"))

    def test_definition_refuses_duplicate_keys_and_webhook_shadowing(self):
        with self.assertRaises(ValidationError):
            graph([parameter("ticket", "string"), parameter("ticket", "integer")])

        entry = {
            "id": "receiver", "kind": "event", "target_node_id": "worker",
            "event": {
                "provider": "webhook", "event": "ready",
                "webhook_mapping": {
                    "event_path": ["status"], "resource_path": ["number"], "version_path": ["sequence"],
                    "inputs": [{"name": "ticket", "path": ["number"], "type": "integer"}],
                },
            },
        }
        with self.assertRaises(ValidationError):
            graph([parameter("ticket", "integer")], entries=[entry])

    def test_mapped_entry_accepts_webhook_and_declared_launch_inputs(self):
        entry = {
            "id": "receiver", "kind": "event", "target_node_id": "worker",
            "event": {
                "provider": "webhook", "event": "ready",
                "webhook_mapping": {
                    "event_path": ["status"], "resource_path": ["number"], "version_path": ["sequence"],
                    "inputs": [{"name": "ticket", "path": ["number"], "type": "integer"}],
                },
            },
        }
        inputs = {
            "ticket": input_binding("ticket"),
            "flag": input_binding("flag"),
            "count": input_binding("count"),
            "mode": input_binding("mode"),
            "prompt": input_binding("prompt"),
        }
        definition = graph([
            parameter("flag", "boolean", default=False),
            parameter("count", "integer", default=0),
            parameter("mode", "string", required=True),
        ], inputs, entries=[entry])

        external = parameters_for_entry(definition, "worker")
        self.assertEqual(
            [parameter.key for parameter in external.parameters], ["flag", "count", "mode"],
        )
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(external, {})
        self.assertEqual(resolve_launch_parameters(external, {"mode": "run"}), {
            "flag": False, "count": 0, "mode": "run",
        })

        with self.assertRaises(ValidationError):
            graph([parameter("flag", "boolean")], {**inputs, "other": input_binding("other")}, entries=[entry])

    def test_duplicate_parameter_inputs_are_refused_before_resolution(self):
        with self.assertRaises(GraphParameterRefusal):
            merge_launch_parameter_inputs({"ticket": "webhook"}, {"ticket": "parameter"})

    def test_external_entry_filter_keeps_only_reachable_bound_declarations(self):
        definition = chain_graph([
            parameter("chat_only", "string", required=True),
            parameter("start_value", "integer", default=7),
            parameter("middle_value", "string", required=True),
            parameter("end_value", "boolean", default=False),
        ])
        start, middle, end = definition.nodes
        definition = definition.model_copy(update={"nodes": (
            start.model_copy(update={"inputs": {"start_value": InputBinding(key="start_value")}}),
            middle.model_copy(update={"inputs": {"middle_value": InputBinding(key="middle_value")}}),
            end.model_copy(update={"inputs": {"end_value": InputBinding(key="end_value")}}),
        )})

        # The chat entry uses the full manifest and still requires its unbound setting.
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(definition, {})

        external_start = parameters_for_entry(definition, "start")
        self.assertEqual(
            [parameter.key for parameter in external_start.parameters],
            ["start_value", "middle_value", "end_value"],
        )
        # A required reachable-but-later declaration continues to apply.
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(external_start, {})
        self.assertEqual(
            resolve_launch_parameters(external_start, {"middle_value": "m"}),
            {"start_value": 7, "middle_value": "m", "end_value": False},
        )
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(external_start, {"chat_only": "blocked"})

        external_middle = parameters_for_entry(definition, "middle")
        self.assertEqual(
            [parameter.key for parameter in external_middle.parameters],
            ["middle_value", "end_value"],
        )
        self.assertEqual(
            resolve_launch_parameters(external_middle, {"middle_value": "m"}),
            {"middle_value": "m", "end_value": False},
        )


class LaunchParameterBindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.graphs = AgentGraphs(SimpleNamespace())
        self.scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="model",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="example", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="worker",
                visit=1, policy_digest="c" * 64, invocation_id=None,
            ),
        )

    async def resolve(self, definition: AgentGraphDefinition, admitted, *, webhook=None):
        module = types.ModuleType("taskonaut.agent_graph_instance")

        async def admitted_parameters(database, db, run_id):
            self.assertEqual(run_id, "turn")
            return admitted

        module.admitted_parameters = admitted_parameters
        webhook_inputs = AsyncMock(return_value=webhook or {})
        with patch.dict(sys.modules, {"taskonaut.agent_graph_instance": module}), \
                patch.object(AgentGraphs, "node_prompt", new=AsyncMock(return_value="prompt")), \
                patch.object(AgentGraphs, "webhook_inputs", new=webhook_inputs):
            result = await self.graphs.resolve_node_inputs(
                object(), self.scope, definition.node("worker"), {}, definition,
            )
        return result, webhook_inputs

    async def test_root_binding_reads_defaults_resolved_at_admission(self):
        definition = graph(
            [parameter("flag", "boolean", default=False), parameter("count", "integer", default=0)],
            {"flag": input_binding("flag"), "count": input_binding("count")},
        )

        admitted = resolve_launch_parameters(definition)
        self.assertEqual((await self.resolve(definition, admitted))[0], {"flag": False, "count": 0})
        with self.assertRaises(PredicateMissing):
            await self.resolve(definition, {})
        self.assertEqual(
            (await self.resolve(definition, {"flag": True, "count": 2}))[0],
            {"flag": True, "count": 2},
        )

    async def test_unbound_parameters_are_not_read_from_live_state(self):
        definition = graph([parameter("flag", "boolean", default=False)])

        module = types.ModuleType("taskonaut.agent_graph_instance")

        async def admitted_parameters(database, db, run_id):
            raise AssertionError("An unbound parameter must not read its admission receipt")

        module.admitted_parameters = admitted_parameters
        with patch.dict(sys.modules, {"taskonaut.agent_graph_instance": module}), \
                patch.object(AgentGraphs, "node_prompt", new=AsyncMock(return_value="prompt")):
            self.assertEqual(
                await self.graphs.resolve_node_inputs(
                    object(), self.scope, definition.node("worker"), {}, definition,
                ),
                {},
            )

    async def test_runtime_revalidates_only_the_bound_subset(self):
        definition = graph(
            [parameter("chat_only", "string", required=True), parameter("marker", "string", required=True)],
            {"marker": input_binding("marker")},
        )

        resolved, _ = await self.resolve(definition, {"marker": "marker-value"})
        self.assertEqual(resolved, {"marker": "marker-value"})

    async def test_optional_unset_parameter_omits_only_its_bound_input(self):
        definition = graph(
            [parameter("note", "string")],
            {"note": input_binding("note"), "prompt": input_binding("prompt")},
        )

        resolved, _ = await self.resolve(definition, {})
        self.assertEqual(resolved, {"prompt": "prompt"})

    async def test_undeclared_webhook_and_reference_inputs_still_fail_closed(self):
        undeclared = graph([], {"other": input_binding("other")})
        with self.assertRaises(PredicateMissing):
            await self.resolve(undeclared, {})

    def test_missing_reference_data_still_fails_closed(self):
        from taskonaut.agent_graph_contracts import ReferenceBinding

        definition = SimpleNamespace(parameters=(), node=lambda identity: SimpleNamespace(outputs=("value",)))
        node = SimpleNamespace(inputs={"value": ReferenceBinding(node_id="producer", field="value")})
        with self.assertRaises(ValueError):
            AgentGraphs.resolve_inputs(node, {}, "prompt", definition)

    async def test_missing_child_input_still_fails_closed(self):
        definition = graph([parameter("note", "string")], {"note": input_binding("note")})
        child_scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="model",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="example", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="worker",
                visit=1, policy_digest="c" * 64, invocation_id="a" * 64,
            ),
        )
        with patch.object(AgentGraphs, "node_prompt", new=AsyncMock(return_value="prompt")), \
                patch.object(AgentGraphs, "_invocation", new=AsyncMock(return_value=object())), \
                patch.object(AgentGraphs, "invocation_inputs", return_value={}), \
                self.assertRaises(PermissionError):
            await self.graphs.resolve_node_inputs(
                object(), child_scope, definition.node("worker"), {}, definition,
            )

    async def test_invalid_admitted_parameters_refuse_the_visit(self):
        definition = graph(
            [parameter("count", "integer", default=0)],
            {"count": input_binding("count")},
        )

        for admitted in ({"count": True}, {"count": 9_007_199_254_740_992}):
            with self.assertRaises(PermissionError, msg=repr(admitted)):
                await self.resolve(definition, admitted)

        # Keys outside this visit's bound declaration are unrelated admissions
        # (for example chat-only settings omitted by an external entry).
        self.assertEqual((await self.resolve(definition, {"count": 0, "unknown": 1}))[0], {"count": 0})

    async def test_parameter_and_webhook_collision_refuses_the_visit(self):
        definition = graph(
            [parameter("ticket", "integer")],
            {"ticket": input_binding("ticket")},
        )

        with self.assertRaises(PermissionError):
            await self.resolve(definition, {"ticket": 3}, webhook={"ticket": 2})


class HistoricalLaunchParameterTests(unittest.TestCase):
    def test_a_document_without_parameters_keeps_its_exact_digest(self):
        original = copy.deepcopy(OLD_GRAPH)
        digest = persisted_content_digest(json.dumps(original))

        parsed = AgentGraphDefinition.model_validate(original)
        self.assertEqual(parsed.parameters, ())
        self.assertEqual(resolve_launch_parameters(parsed, {}), {})
        self.assertEqual(persisted_content_digest(json.dumps(original)), digest)
        self.assertEqual(GraphPortable.model_validate({"definition": original, "digest": digest}).digest, digest)

    def test_a_document_without_folder_defaults_keeps_its_exact_digest(self):
        original = copy.deepcopy(BASE_GRAPH)
        original["parameters"] = [parameter("project", "string")]
        digest = persisted_content_digest(json.dumps(original))

        parsed = AgentGraphDefinition.model_validate(original)
        self.assertNotIn("folder_defaults", parsed.parameters[0].model_dump(mode="json"))
        self.assertEqual(GraphPortable.model_validate({"definition": original, "digest": digest}).digest, digest)


class FolderDefaultContractTests(unittest.TestCase):
    def test_authoring_checks_folder_names_values_and_choices(self):
        for defaults in ({"": 1}, {"   ": 1}, {"\0x": 1}, {"x" * 201: 1}, {"Docs": "1"},
                         {"Docs": True}, {"Docs": 2}, {str(i): 1 for i in range(33)}):
            with self.subTest(defaults=defaults), self.assertRaises(ValidationError):
                graph([parameter("project", "integer", choices=[1], folder_defaults=defaults)])

    def test_folder_values_keep_types_and_only_fill_absent_parameters(self):
        definition = graph([
            parameter("project", "string", required=True, folder_defaults={"Docs": "0-15", "Help": "0-15"}),
            parameter("page", "integer", default=1, folder_defaults={"Docs": 0}),
            parameter("summary", "boolean", default=True, folder_defaults={"Docs": False}),
        ])
        with self.assertRaises(GraphParameterRefusal):
            resolve_launch_parameters(definition, {})
        resolved = resolve_launch_parameters(definition, folder="Docs")
        self.assertEqual(resolved, {"project": "0-15", "page": 0, "summary": False})
        self.assertIs(type(resolved["page"]), int)
        self.assertIs(resolved["summary"], False)
        self.assertEqual(resolve_launch_parameters(definition, {"page": 3}, folder="Help"),
                         {"project": "0-15", "page": 3, "summary": True})
