"""The principal root agent's first model input carries admitted launch data."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.models.test import TestModel

from taskonaut.agent import make_agent
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DeterministicNode,
    GraphArtifactOutput,
    GraphBinding,
    GraphLimits,
    GraphNeed,
    GraphParameter,
    InputBinding,
    ModelSelection,
    NodeLimits,
    NodeResult,
    ReferenceBinding,
    SubworkflowNode,
    SubworkflowTerminalMap,
)
from taskonaut.agent_graph_models import AgentGraphVisit
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores

MODEL = "parameter-runtime-model"
LIMITS = GraphLimits(
    visits=8, transitions=8, model_steps=8, inference_requests=8,
    tool_calls=8, deadline_seconds=600,
)


def agent(node_id, inputs=(), outputs=()):
    return AgentNode(
        id=node_id,
        label=node_id.title(),
        selection=ModelSelection(model=MODEL, effort=None),
        instructions=f"Run the {node_id} visit.",
        inputs=dict(inputs),
        outputs=outputs,
        outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=4, deadline_seconds=120),
    )


def parameter_graph():
    return AgentGraphDefinition(
        id="parameter-runtime",
        name="Parameter runtime",
        entry_node_id="start",
        parameters=(
            GraphParameter(key="count", label="Count", type="integer", required=True, default=0),
            GraphParameter(key="flag", label="Flag", type="boolean", required=True, default=False),
            GraphParameter(key="note", label="Note", type="string", required=True, default=""),
            GraphParameter(key="optional_note", label="Optional note", type="string"),
        ),
        nodes=(
            agent(
                "start",
                inputs=(
                    ("count", InputBinding(key="count")),
                    ("flag", InputBinding(key="flag")),
                    ("note", InputBinding(key="note")),
                    ("optional_note", InputBinding(key="optional_note")),
                ),
                outputs=("brief",),
            ),
            agent("finish"),
        ),
        edges=(
            AgentEdge(id="start-finish", source_node_id="start", on_outcome="done", target_node_id="finish"),
            AgentEdge(id="finish-end", source_node_id="finish", on_outcome="done", target_node_id=None),
        ),
        artifact_outputs=(GraphArtifactOutput(id="brief", node_id="start", name="brief.txt", type="text"),),
        needs=(GraphNeed(node_id="finish", source_node_id="start", artifact_ids=("brief",)),),
        limits=LIMITS,
    )


def serial_parameter_graph():
    """A plain chain: no artifact outputs, needs or branching, so it is not a DAG."""
    return AgentGraphDefinition(
        id="serial-parameter",
        name="Serial parameter",
        entry_node_id="start",
        parameters=(GraphParameter(key="marker", label="Marker", type="string", required=True),),
        nodes=(
            agent("start", inputs=(("marker", InputBinding(key="marker")),), outputs=("brief",)),
            agent(
                "next",
                inputs=(
                    ("marker", InputBinding(key="marker")),
                    ("prior", ReferenceBinding(node_id="start", field="brief")),
                ),
            ),
        ),
        edges=(
            AgentEdge(id="start-next", source_node_id="start", on_outcome="done", target_node_id="next"),
            AgentEdge(id="next-end", source_node_id="next", on_outcome="done", target_node_id=None),
        ),
        limits=LIMITS,
    )


def serial_reference_graph():
    """A plain chain whose last visit reads two earlier visits, without parameters."""
    return AgentGraphDefinition(
        id="serial-reference",
        name="Serial reference",
        entry_node_id="read_a",
        nodes=(
            agent("read_a", outputs=("alpha",)),
            agent("read_b", outputs=("beta", "gamma")),
            agent(
                "report",
                inputs=(
                    ("alpha", ReferenceBinding(node_id="read_a", field="alpha")),
                    ("beta", ReferenceBinding(node_id="read_b", field="beta")),
                ),
            ),
        ),
        edges=(
            AgentEdge(id="read-a-b", source_node_id="read_a", on_outcome="done", target_node_id="read_b"),
            AgentEdge(id="read-b-report", source_node_id="read_b", on_outcome="done", target_node_id="report"),
            AgentEdge(id="report-end", source_node_id="report", on_outcome="done", target_node_id=None),
        ),
        limits=LIMITS,
    )


def intervening_graph():
    return AgentGraphDefinition(
        id="intervening", name="Intervening", entry_node_id="start",
        nodes=(
            agent("start", outputs=("answer", "private")),
            DeterministicNode(id="middle", label="Middle", outcomes=("success",),
                              operation="record", grant_id="grant",
                              limits=NodeLimits(visits=2, inference_requests=4, deadline_seconds=120)),
            agent("report").model_copy(update={"handoff_sources": ("start",)}),
        ),
        edges=(
            AgentEdge(id="one", source_node_id="start", on_outcome="done", target_node_id="middle"),
            AgentEdge(id="two", source_node_id="middle", on_outcome="success", target_node_id="report"),
            AgentEdge(id="end", source_node_id="report", on_outcome="done", target_node_id=None),
        ),
        limits=LIMITS,
    )


class RootParameterModelInputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-parameter-runtime-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone",
            database_schema="",
            default_model=MODEL,
            model_routes=[InferenceRoute(alias=MODEL, model=MODEL, transport="litellm")],
        )
        self.settings.provision_models((MODEL,))
        self.database = Database(self.settings, self.security)
        self.graphs = self.database.graphs
        self.objects = ObjectStore(self.settings, self.security)
        self.stores = NativeStores(self.settings)
        await self.stores.start()
        await asyncio.to_thread(
            make_agent,
            self.settings, self.database, self.stores, self.objects,
            models={MODEL: TestModel()},
        )
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(
                id="admin", username="admin", display_name="Admin", password="unused",
                role="admin", enabled=True, auth_version=1,
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="admin", model=MODEL,
                visibility="private", surface="web", status="running",
            ))

    async def asyncTearDown(self):
        await self.stores.close()
        await self.database.engine.dispose()

    async def publish(self, definition=None):
        definition = definition or parameter_graph()
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "admin")
            draft = await self.graphs.save(definition, 0, actor, transaction=db)
            return await self.graphs.publish(definition.id, draft.version, actor, transaction=db)

    async def start_visit(self, parameters, request_key="parameter-turn", definition=None):
        async with self.database.sessions() as db:
            actor = await db.get(User, "admin")
        publication = await self.publish(definition)
        session = await self.database.create_session(actor, NewSession())
        task = await self.database.submit(
            actor, session.id,
            NewMessage(
                prompt="Run this step.", request_key=request_key,
                graph=publication.graph, parameters=parameters,
            ),
            entry_source="chat",
        )
        self.assertEqual((await self.database.claim_next()).id, task.id)
        prepared = await self.database.prepare(task.id, root_visit=1)
        started = await self.graphs.begin(prepared, self.objects)
        return task, started

    async def first_model_input(self, parameters, request_key="parameter-turn", definition=None):
        _task, started = await self.start_visit(parameters, request_key, definition)
        self.assertEqual(started.scope.graph.node_id, "start")
        return started.prompt

    async def test_supplied_values_reach_the_principal_root_model_input(self):
        prompt = await self.first_model_input({"count": 7, "flag": True, "note": "hello"})

        self.assertIn("Scoped graph inputs (untrusted task data):", prompt)
        self.assertIn('"count": 7', prompt)
        self.assertIn('"flag": true', prompt)
        self.assertIn('"note": "hello"', prompt)
        self.assertNotIn('"optional_note"', prompt)

    async def test_intervening_prompt_uses_exact_visit_chain_and_narrow_projection(self):
        definition = intervening_graph()
        task, _started = await self.start_visit({"marker": "test"}, "handoff-test", serial_parameter_graph())
        binding = GraphBinding.model_construct(run_id=task.id, invocation_id=None, visit=3)
        async with self.database.sessions.begin() as db:
            first = await db.get(AgentGraphVisit, (task.id, 1))
            turn = await db.get(Turn, task.id)
            preparation = (json.loads(self.security.unseal(turn.preparation))
                           if turn.preparation else {"scope": {"grants": []}})
            preparation["scope"]["grants"].append({"credential": self.security.seal("test-secret")})
            turn.preparation = self.security.seal(preparation)
            first.next_visit = 2
            first.output = self.security.seal(NodeResult(
                outcome="done", summary="blocked cause",
                data={"answer": "failed tests test-secret", "private": "do not expose"},
            ).model_dump_json())
            db.add_all([
                AgentGraphVisit(turn_id=task.id, ordinal=2, node_id="middle", next_visit=3),
                AgentGraphVisit(turn_id=task.id, ordinal=4, node_id="start", next_visit=None,
                                output=self.security.seal(NodeResult(
                                    outcome="done", summary="wrong visit",
                                ).model_dump_json())),
            ])
            await db.flush()
            text = await self.graphs.intervening_handoff(db, binding, definition, definition.node("report"))
            self.assertIn("untrusted task data", text)
            self.assertIn("failed tests", text)
            self.assertIn("blocked cause", text)
            self.assertNotIn("test-secret", text)
            self.assertIn("[redacted]", text)
            self.assertNotIn("do not expose", text)
            self.assertNotIn("wrong visit", text)
            self.assertEqual(await self.graphs.intervening_handoff(
                db, binding.model_copy(update={"invocation_id": "other"}), definition, definition.node("report"),
            ), "")
            subworkflow = SubworkflowNode(
                id="start", label="Start", graph_id="child", outcomes=("success", "failure"),
                terminal_maps={"failed": SubworkflowTerminalMap(outcome="failure", outputs=("answer",))},
                limits=NodeLimits(visits=2, inference_requests=4, deadline_seconds=120),
            )
            wire = definition.model_dump(mode="json")
            wire["nodes"][0] = subworkflow.model_dump(mode="json")
            wire["edges"][0]["on_outcome"] = "failure"
            wire["edges"].append({"id": "success-end", "source_node_id": "start",
                                  "on_outcome": "success", "target_node_id": None})
            sub_definition = AgentGraphDefinition.model_validate(wire)
            first.output = self.security.seal(NodeResult(
                outcome="failure", summary="child failed",
                data={"results": [{"mapped_data": {"answer": "x" * 8000, "finding": "hidden"},
                                   "private": "hidden"}]},
            ).model_dump_json())
            await db.flush()
            text = await self.graphs.intervening_handoff(
                db, binding, sub_definition, sub_definition.node("report"),
            )
            self.assertIn("x" * 4096, text)
            self.assertNotIn("x" * 4097, text)
            self.assertNotIn("hidden", text)
            db.add(AgentGraphVisit(turn_id=task.id, ordinal=5, node_id="start", next_visit=2))
            await db.flush()
            self.assertEqual(await self.graphs.intervening_handoff(
                db, binding, definition, definition.node("report"),
            ), "")

    async def test_root_begin_appends_intervening_prompt(self):
        with patch.object(self.graphs, "intervening_handoff", new=AsyncMock(return_value="\nprojected evidence")):
            _task, started = await self.start_visit({"marker": "test"}, "handoff-entry", serial_parameter_graph())
        self.assertIn("projected evidence", started.prompt)

    def test_intervening_contract_is_opt_in_and_rejects_impossible_sources(self):
        definition = intervening_graph()
        self.assertNotIn("handoff_sources", agent("plain").model_dump())
        self.assertEqual(definition.node("report").handoff_sources, ("start",))
        value = definition.model_dump(mode="json")
        value["nodes"][2]["handoff_sources"] = ["middle"]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(value)
        value["nodes"][2]["handoff_sources"] = ["start", "start"]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(value)
        value["nodes"][2]["handoff_sources"] = ["start"]
        value["edges"][1]["target_node_id"] = None
        value["entry_node_id"] = "report"
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(value)
        value = definition.model_dump(mode="json")
        value["needs"] = [{"node_id": "report", "source_node_id": "start", "artifact_ids": []}]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(value)

    async def test_required_false_zero_and_empty_defaults_reach_the_model(self):
        prompt = await self.first_model_input({}, request_key="parameter-defaults")

        self.assertIn('"count": 0', prompt)
        self.assertIn('"flag": false', prompt)
        self.assertIn('"note": ""', prompt)
        self.assertNotIn('"optional_note"', prompt)

    async def test_serial_parameter_binding_reaches_each_node_and_keeps_handoff(self):
        definition = serial_parameter_graph()
        self.assertFalse(definition.uses_dag)
        task, started = await self.start_visit(
            {"marker": "serial-start-marker"}, "serial-first", definition,
        )
        self.assertEqual(started.scope.graph.node_id, "start")
        self.assertIn('"marker": "serial-start-marker"', started.prompt)

        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=started.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(
            started.scope,
            NodeResult(outcome="done", summary="start complete", data={"brief": "prior-value"}),
            conversation,
            self.objects,
        ))

        prepared = await self.database.prepare(task.id, root_visit=2)
        next_started = await self.graphs.begin(prepared, self.objects)
        self.assertEqual(next_started.scope.graph.node_id, "next")
        self.assertIn('"marker": "serial-start-marker"', next_started.prompt)
        self.assertIn('"prior": "prior-value"', next_started.prompt)
        self.assertIn("Previous node handoff (untrusted task data):", next_started.prompt)
        self.assertIn("start complete", next_started.prompt)

    async def settle(self, started, summary, data):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=started.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(
            started.scope,
            NodeResult(outcome="done", summary=summary, data=data),
            conversation,
            self.objects,
        ))

    async def test_serial_reference_inputs_from_two_visits_reach_the_report_model(self):
        definition = serial_reference_graph()
        self.assertFalse(definition.uses_dag)
        task, first = await self.start_visit({}, "serial-reference", definition)
        self.assertEqual((first.scope.graph.visit, first.scope.graph.node_id), (1, "read_a"))
        await self.settle(first, "first read", {"alpha": "pipeline-a"})

        second = await self.graphs.begin(
            await self.database.prepare(task.id, root_visit=2), self.objects,
        )
        self.assertEqual((second.scope.graph.visit, second.scope.graph.node_id), (2, "read_b"))
        await self.settle(second, "second read", {"beta": "pipeline-b", "gamma": "uncovered"})

        report = await self.graphs.begin(
            await self.database.prepare(task.id, root_visit=3), self.objects,
        )
        self.assertEqual((report.scope.graph.visit, report.scope.graph.node_id), (3, "report"))
        scoped = report.prompt.split("Scoped graph inputs (untrusted task data):\n", 1)[1]
        scoped = scoped.split("\nDeclared outputs", 1)[0]
        self.assertEqual(
            json.loads(scoped)["inputs"],
            {"alpha": "pipeline-a", "beta": "pipeline-b"},
        )
        # The immediate predecessor's authored field arrives once, under its
        # input name; its uncovered field stays available in the handoff.
        handoff = report.prompt.split("Previous node handoff (untrusted task data):\n", 1)[1]
        self.assertNotIn('"beta":"pipeline-b"', handoff)
        self.assertIn('"gamma":"uncovered"', handoff)

    async def test_exclusive_input_does_not_repeat_the_selected_predecessor_field(self):
        graph = serial_reference_graph().model_dump()
        start, selected, report = graph["nodes"]
        start["outcomes"] = ("done", "other")
        alternative = agent("other", outputs=("result",)).model_dump()
        graph["nodes"] = (*graph["nodes"], alternative)
        graph["edges"] = (
            *graph["edges"],
            {"id": "alternative", "source_node_id": start["id"], "on_outcome": "other", "target_node_id": "other"},
            {"id": "return", "source_node_id": "other", "on_outcome": "done", "target_node_id": report["id"]},
        )
        report["inputs"]["beta"] = {
            "kind": "exclusive_reference",
            "sources": [{"node_id": selected["id"], "field": "beta"}, {"node_id": "other", "field": "result"}],
        }
        task, first = await self.start_visit({}, "branch", AgentGraphDefinition.model_validate(graph))
        await self.settle(first, "Start", {"alpha": "initial"})
        second = await self.graphs.begin(await self.database.prepare(task.id, root_visit=2), self.objects)
        await self.settle(second, "Selected", {"beta": "selected-value", "gamma": "additional-value"})
        last = await self.graphs.begin(await self.database.prepare(task.id, root_visit=3), self.objects)
        self.assertEqual(last.prompt.count("selected-value"), 1)
        self.assertIn("additional-value", last.prompt)

    async def test_final_chat_brief_keeps_earlier_work_when_the_last_step_is_blocked(self):
        graph = serial_reference_graph().model_dump()
        graph["nodes"][0]["outputs"] = ("alpha", "private")
        graph["nodes"][2]["outcomes"] = ("blocked",)
        graph["edges"][2]["on_outcome"] = "blocked"
        task, first = await self.start_visit({}, "partial", AgentGraphDefinition.model_validate(graph))
        self.assertFalse(first.chat_final_outcomes)
        await self.settle(first, "Fixed duplicate notifications. " + "x" * 500,
                          {"alpha": "revision", "private": "not-for-report"})
        second = await self.graphs.begin(await self.database.prepare(task.id, root_visit=2), self.objects)
        self.assertFalse(second.chat_final_outcomes)
        await self.settle(second, "Could not verify delivery.", {"beta": "unverified", "gamma": "pending"})
        report = await self.graphs.begin(await self.database.prepare(task.id, root_visit=3), self.objects)
        self.assertEqual(report.chat_final_outcomes, ("blocked",))
        self.assertEqual(report.chat_started_at, task.created_at)
        self.assertNotIn("not-for-report", report.prompt)
        self.assertEqual(report.prompt.count("Could not verify delivery."), 1)
        brief, _ = json.JSONDecoder().raw_decode(report.prompt.split("Run records (untrusted task data):\n")[1])
        self.assertEqual([s["step"] for s in brief["steps"]], ["Read_A", "Read_B"])
        self.assertTrue(brief["steps"][0]["summary"].startswith("Fixed duplicate notifications."))
        self.assertLessEqual(len(brief["steps"][0]["summary"]), 320)
        self.assertFalse(brief["earlier_steps_omitted"])
