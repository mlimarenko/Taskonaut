"""The principal root agent's first model input carries admitted launch data."""

import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.models.test import TestModel
from sqlalchemy import update

from taskonaut.agent import make_agent
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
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
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphVisit
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.database import Database
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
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


def serial_chain_graph():
    """A plain four-step chain without declared inputs or parameters."""
    return AgentGraphDefinition(
        id="serial-chain", name="Serial chain", entry_node_id="a",
        nodes=(agent("a"), agent("b"), agent("c"), agent("report")),
        edges=(
            AgentEdge(id="a-b", source_node_id="a", on_outcome="done", target_node_id="b"),
            AgentEdge(id="b-c", source_node_id="b", on_outcome="done", target_node_id="c"),
            AgentEdge(id="c-report", source_node_id="c", on_outcome="done", target_node_id="report"),
            AgentEdge(id="report-end", source_node_id="report", on_outcome="done", target_node_id=None),
        ),
        limits=LIMITS,
    )


def long_serial_graph():
    """One early repair followed by a long serial predicate loop."""
    return AgentGraphDefinition(
        id="long-serial", name="Long serial", entry_node_id="repair",
        nodes=(
            agent("repair"),
            ConditionNode(
                id="check", label="Check", predicate="True",
                outcomes=("true", "false", "missing", "error"),
                limits=NodeLimits(visits=64, inference_requests=4, deadline_seconds=120),
            ),
            agent("final"),
        ),
        edges=(
            AgentEdge(id="repair-check", source_node_id="repair", on_outcome="done", target_node_id="check"),
            AgentEdge(id="check-true", source_node_id="check", on_outcome="true", target_node_id="final"),
            AgentEdge(id="check-false", source_node_id="check", on_outcome="false", target_node_id="check"),
            AgentEdge(id="check-missing", source_node_id="check", on_outcome="missing", target_node_id="final"),
            AgentEdge(id="check-error", source_node_id="check", on_outcome="error", target_node_id="final"),
            AgentEdge(id="final-end", source_node_id="final", on_outcome="done", target_node_id=None),
        ),
        limits=GraphLimits(
            visits=64, transitions=64, model_steps=16, inference_requests=16,
            tool_calls=16, deadline_seconds=3600,
        ),
    )


def read_only_serial_graph():
    """Repeated reads followed by a decision and cleanup."""
    return AgentGraphDefinition(
        id="read-only-serial", name="Read-only serial", entry_node_id="repair",
        nodes=(
            agent("repair"),
            DeterministicNode(
                id="read", label="Read", operation="gitlab_projects", grant_id="grant",
                outcomes=("success", "failure"), error_outcome="failure",
                limits=NodeLimits(visits=64, inference_requests=4, deadline_seconds=120),
            ),
            ConditionNode(
                id="check", label="Verify result", predicate="True",
                outcomes=("true", "false", "missing", "error"),
                limits=NodeLimits(visits=1, inference_requests=0),
            ),
            DeterministicNode(
                id="cleanup", label="Release", operation="youtrack_issue_stop", grant_id="grant",
                outcomes=("success",), limits=NodeLimits(visits=1, inference_requests=0),
            ),
            agent("final"),
        ),
        edges=(
            AgentEdge(id="repair-read", source_node_id="repair", on_outcome="done", target_node_id="read"),
            AgentEdge(id="read-read", source_node_id="read", on_outcome="success", target_node_id="read"),
            AgentEdge(id="read-check", source_node_id="read", on_outcome="failure", target_node_id="check"),
            *(AgentEdge(id=f"check-{outcome}", source_node_id="check", on_outcome=outcome, target_node_id="cleanup")
              for outcome in ("true", "false", "missing", "error")),
            AgentEdge(id="cleanup-final", source_node_id="cleanup", on_outcome="success", target_node_id="final"),
            AgentEdge(id="final-end", source_node_id="final", on_outcome="done", target_node_id=None),
        ),
        limits=GraphLimits(
            visits=64, transitions=64, model_steps=16, inference_requests=16,
            tool_calls=16, deadline_seconds=3600,
        ),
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
                terminal_maps={"failed": SubworkflowTerminalMap(outcome="failure", outputs=("answer", "failure_reason"))},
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
                data={"results": [{"mapped_data": {"answer": "x" * 8000, "finding": "hidden",
                                                    "failure_reason": "commit_size_limit"},
                                   "private": "hidden"}]},
            ).model_dump_json())
            await db.flush()
            text = await self.graphs.intervening_handoff(
                db, binding, sub_definition, sub_definition.node("report"),
            )
            self.assertIn("x" * 4096, text)
            self.assertNotIn("x" * 4097, text)
            self.assertIn('"failure_reason":"commit_size_limit"', text)
            self.assertNotIn("hidden", text)
            operation = DeterministicNode(
                id="start", label="Commit", operation="gitlab_create_commit", grant_id="grant",
                outcomes=("success", "failure"), error_outcome="failure", outputs=("failure_reason", "branch"),
                limits=NodeLimits(visits=2, inference_requests=4, deadline_seconds=120),
            )
            wire["nodes"][0] = operation.model_dump(mode="json")
            direct = AgentGraphDefinition.model_validate(wire)
            for outcome in ("failure", "success"):
                first.output = self.security.seal(NodeResult(
                    outcome=outcome, summary="Operation result",
                    data={"failure_reason": "commit_file_size_limit", "branch": "hidden", "answer": "hidden"},
                ).model_dump_json())
                await db.flush()
                text = await self.graphs.intervening_handoff(db, binding, direct, direct.node("report"))
                if outcome == "failure":
                    self.assertIn('"failure_reason":"commit_file_size_limit"', text)
                    self.assertNotIn("hidden", text)
                else:
                    self.assertEqual(text, "")
            wire["nodes"][0]["outputs"] = ["branch"]
            with self.assertRaises(ValueError):
                AgentGraphDefinition.model_validate(wire)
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

    async def settle(self, started, summary, data, outcome="done"):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=started.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(
            started.scope,
            NodeResult(outcome=outcome, summary=summary, data=data),
            conversation,
            self.objects,
        ))

    async def set_started_offsets(self, task_id, offsets):
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, task_id)
            origin = datetime.fromisoformat(turn.created_at)
            for ordinal, seconds in offsets.items():
                visit = await db.get(AgentGraphVisit, (task_id, ordinal))
                visit.started_at = (origin + timedelta(seconds=seconds)).isoformat()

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

    async def test_review_return_cannot_be_supplied_by_a_caller(self):
        key = "taskonaut.review_return"
        with self.assertRaises(ValueError):
            GraphParameter(key=key, label="Return", type="boolean")
        task, _ = await self.start_visit({}, "owner", serial_chain_graph())
        async with self.database.sessions() as db:
            with (patch.object(self.graphs, "webhook_inputs", new=AsyncMock(return_value={key: True})),
                  self.assertRaises(PermissionError)):
                await self.graphs.root_input_values(db, task.id, serial_chain_graph(), {key})

    def review_completion_terms(self, *, completion):
        deployment = {
            "kind": "deployment", "target": "staging", "source_sha": "a" * 40,
            "manifest_digest": "b" * 64, "artifact_digest": "c" * 64,
            "minimum_generation": 1, "recovery_outcome": "rollback_ready",
        }
        if completion:
            deployment["review_completion"] = {"submission_id": "d" * 64, "checks": ["health"]}
        return EngineeringGoalTerms.model_validate({
            "version": 1, "allowed_targets": ["grant:grant"], "allowed_effects": ["read", "write"],
            "deadline": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            "acceptance_phase": "runtime",
            "acceptance_policy": {
                "kind": "git", "grant_id": "grant", "project_id": "1", "ref": "main",
                "pipeline_source": "push",
            },
            "deployment": deployment,
        })

    async def seed_goal_contract(self, task, terms, *, snapshot=None, generation=1, session_id=None):
        session_id = session_id or task.session_id
        snapshot = snapshot or GoalContractSnapshot(
            generation=generation, session_id=session_id,
            objective="Ship deployment", terms=terms,
        )
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id=session_id, owner_id="admin", auth_version=1,
                objective=self.security.seal("Ship deployment"), status="active",
                generation=generation, model=MODEL, connections="[]",
                grants_key="grants", contract_terms=self.security.seal(terms.model_dump_json()),
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id=task.id, session_id=session_id, generation=generation,
                contract_snapshot=self.security.seal(snapshot.model_dump_json()),
            ))
            await db.flush()
        return snapshot

    async def test_review_completion_comes_only_from_the_sealed_root_goal_contract(self):
        key = "taskonaut.review_completion"
        with self.assertRaises(ValueError):
            GraphParameter(key=key, label="Completion", type="boolean")
        definition = serial_chain_graph()
        task, _ = await self.start_visit({}, "completion-absent", definition)
        async with self.database.sessions() as db:
            self.assertEqual(await self.graphs.root_input_values(db, task.id, definition, {key}), {key: False})
        terms = self.review_completion_terms(completion=True)
        await self.seed_goal_contract(task, terms)
        async with self.database.sessions() as db:
            self.assertEqual(await self.graphs.root_input_values(db, task.id, definition, {key}), {key: True})
            with (patch.object(self.graphs, "webhook_inputs", new=AsyncMock(return_value={key: False})),
                  self.assertRaises(PermissionError)):
                await self.graphs.root_input_values(db, task.id, definition, {key})

    async def test_review_completion_is_false_without_review_completion_terms(self):
        key = "taskonaut.review_completion"
        definition = serial_chain_graph()
        task, _ = await self.start_visit({}, "completion-terms-absent", definition)
        await self.seed_goal_contract(task, self.review_completion_terms(completion=False))
        async with self.database.sessions() as db:
            self.assertEqual(await self.graphs.root_input_values(db, task.id, definition, {key}), {key: False})

        plain_definition = serial_chain_graph().model_copy(update={"id": "serial-chain-plain"})
        plain_task, _ = await self.start_visit({}, "completion-plain-goal", plain_definition)
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id=plain_task.session_id, owner_id="admin", auth_version=1,
                objective=self.security.seal("Ship deployment"), status="active",
                generation=1, model=MODEL, connections="[]", grants_key="grants",
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id=plain_task.id, session_id=plain_task.session_id, generation=1,
            ))
        async with self.database.sessions() as db:
            self.assertEqual(
                await self.graphs.root_input_values(db, plain_task.id, plain_definition, {key}), {key: False},
            )

    async def test_review_completion_tampering_fails_closed(self):
        key = "taskonaut.review_completion"
        definition = serial_chain_graph()
        task, _ = await self.start_visit({}, "completion-tamper", definition)
        terms = self.review_completion_terms(completion=True)
        snapshot = await self.seed_goal_contract(task, terms)
        bad_snapshot = snapshot.model_copy(update={"generation": 2})
        other_session = snapshot.model_copy(update={"session_id": "session"})
        plain_terms = self.review_completion_terms(completion=False)
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="admin", auth_version=1,
                objective=self.security.seal("Ship deployment"), status="active",
                generation=1, model=MODEL, connections="[]", grants_key="grants",
            ))
            await db.flush()

        async def tamper(binding_changes=None, goal_changes=None):
            async with self.database.sessions.begin() as db:
                await db.execute(
                    update(GoalTurn).where(GoalTurn.turn_id == task.id).values(
                        contract_snapshot=self.security.seal(snapshot.model_dump_json()),
                        session_id=task.session_id, generation=1,
                    )
                )
                await db.execute(
                    update(Goal).where(Goal.session_id == task.session_id).values(
                        generation=1, contract_terms=self.security.seal(terms.model_dump_json()),
                    )
                )
                if binding_changes:
                    await db.execute(
                        update(GoalTurn).where(GoalTurn.turn_id == task.id).values(**binding_changes)
                    )
                if goal_changes:
                    await db.execute(
                        update(Goal).where(Goal.session_id == task.session_id).values(**goal_changes)
                    )
            async with self.database.sessions() as db:
                with self.assertRaises(PermissionError):
                    await self.graphs.root_input_values(db, task.id, definition, {key})

        await tamper({"contract_snapshot": "tampered"})
        await tamper({"contract_snapshot": self.security.seal(bad_snapshot.model_dump_json())})
        await tamper({"contract_snapshot": self.security.seal(other_session.model_dump_json())})
        await tamper({"session_id": "session"})
        await tamper({"generation": 2})
        await tamper(goal_changes={"contract_terms": self.security.seal(plain_terms.model_dump_json())})
        await tamper(goal_changes={"generation": 2})
        await tamper(goal_changes={"contract_terms": "tampered"})

    async def test_refused_repair_preserves_only_the_declared_blocked_reason(self):
        task, _ = await self.start_visit({}, "blocked-child", serial_chain_graph())
        review = SubworkflowNode(
            id="a", label="Review", graph_id="review", outcomes=("approved", "blocked"),
            success_outcome="approved", failure_outcome="blocked",
            terminal_maps={"blocked": SubworkflowTerminalMap(outcome="failure", outputs=("answer",))},
            limits=NodeLimits(visits=1, inference_requests=0, deadline_seconds=120),
        )
        repair = review.model_copy(update={
            "id": "b", "label": "Repair", "inputs": {"review": ReferenceBinding(node_id="a", field="results")},
        })
        graph = serial_chain_graph().model_dump(mode="json")
        graph["nodes"][:2] = [n.model_dump(mode="json") for n in (review, repair)]
        graph["nodes"][2] = DeterministicNode(
            id="c", label="Cleanup", operation="record", grant_id="grant",
            outcomes=("done",), success_outcome="done", limits=review.limits,
        ).model_dump(mode="json")
        graph["nodes"][3]["handoff_sources"] = ["b"]
        for node, edge in zip((review, repair), graph["edges"][:2], strict=True):
            edge["on_outcome"] = "blocked"
            graph["edges"].append({"id": node.id + "-end", "source_node_id": node.id,
                                   "on_outcome": "approved", "target_node_id": None})
        definition = AgentGraphDefinition.model_validate(graph)
        binding = GraphBinding.model_construct(run_id=task.id, invocation_id=None, node_id="report", visit=4)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, task.id)
            first = await db.get(AgentGraphVisit, (task.id, 1))
            for i, node in enumerate(("a", "b", "c"), 1):
                visit = first if i == 1 else AgentGraphVisit(turn_id=task.id, ordinal=i, node_id=node)
                mapped = {"answer": "Missing renderer. " + "x" * 500, "finding": "private"} if i == 1 else {}
                raw = NodeResult(outcome="blocked" if i < 3 else "done", summary="Subworkflow settled 1 item(s); 0 succeeded.",
                                 data={"results": [{"mapped_data": mapped}]}).model_dump_json()
                visit.next_visit, visit.output, visit.output_digest = i + 1, self.security.seal(raw), persisted_content_digest(raw)
                db.add(visit)
            await db.flush()
            brief = await self.graphs.chat_run_brief(db, turn, binding, definition)
            self.assertIn("Missing renderer.", brief)
            self.assertNotIn("0 succeeded", brief)
            self.assertEqual(await self.graphs.intervening_handoff(
                db, binding, definition, definition.node("report"),
            ), "")
            self.assertNotIn("x" * 320, brief)
            self.assertNotIn("private", brief)
            first.output_digest = "0" * 64
            await db.flush()
            self.assertNotIn("Missing renderer.", await self.graphs.chat_run_brief(db, turn, binding, definition))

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

    async def test_short_serial_chat_brief_keeps_all_steps_with_elapsed_time(self):
        task, first = await self.start_visit({}, "short-recap", serial_chain_graph())
        await self.settle(first, "Prepared change.", {})
        second = await self.graphs.begin(await self.database.prepare(task.id, root_visit=2), self.objects)
        await self.settle(second, "Verified change.", {})
        third = await self.graphs.begin(await self.database.prepare(task.id, root_visit=3), self.objects)
        await self.settle(third, "Report ready.", {})
        await self.set_started_offsets(task.id, {1: 60, 2: 120, 3: 180})
        report = await self.graphs.begin(await self.database.prepare(task.id, root_visit=4), self.objects)
        self.assertEqual(report.chat_final_outcomes, ("done",))
        brief, _ = json.JSONDecoder().raw_decode(
            report.prompt.split("Run records (untrusted task data):\n")[1],
        )
        self.assertFalse(brief["earlier_steps_omitted"])
        self.assertEqual([s["step"] for s in brief["steps"]], ["A", "B", "C"])
        self.assertEqual([s["elapsed_seconds"] for s in brief["steps"]], [60, 120, 180])
        self.assertEqual(
            [s.get("summary") for s in brief["steps"]],
            ["Prepared change.", "Verified change.", None],
        )
        self.assertEqual(report.prompt.count("Report ready."), 1)

    async def test_long_serial_chat_brief_samples_earlier_repair_milestone(self):
        task, repair = await self.start_visit({}, "long-recap", long_serial_graph())
        self.assertEqual(repair.scope.graph.node_id, "repair")
        await self.settle(repair, "Repaired the real issue.", {})
        for index in range(14):
            check = await self.graphs.begin(
                await self.database.prepare(task.id, root_visit=index + 2), self.objects,
            )
            self.assertEqual(check.scope.graph.node_id, "check")
            await self.settle(check, f"Poll {index}.", {}, outcome="false")
        last_check = await self.graphs.begin(
            await self.database.prepare(task.id, root_visit=16), self.objects,
        )
        self.assertEqual(last_check.scope.graph.node_id, "check")
        await self.settle(last_check, "Check passed.", {}, outcome="true")
        await self.set_started_offsets(task.id, {ordinal: ordinal * 60 for ordinal in range(1, 17)})
        final = await self.graphs.begin(
            await self.database.prepare(task.id, root_visit=17), self.objects,
        )
        self.assertEqual(final.chat_final_outcomes, ("done",))
        brief, _ = json.JSONDecoder().raw_decode(
            final.prompt.split("Run records (untrusted task data):\n")[1],
        )
        self.assertTrue(brief["earlier_steps_omitted"])
        self.assertLessEqual(len(brief["steps"]), 12)
        self.assertEqual(brief["steps"][0]["step"], "Repair")
        self.assertEqual(brief["steps"][0]["summary"], "Repaired the real issue.")
        self.assertEqual(brief["steps"][0]["elapsed_seconds"], 60)
        self.assertEqual(brief["steps"][-1]["step"], "Check")
        self.assertEqual(brief["steps"][-1]["outcome"], "true")
        self.assertEqual(brief["steps"][-1]["elapsed_seconds"], 960)
        self.assertNotIn("summary", brief["steps"][-1])
        self.assertTrue(all(step["step"] == "Check" for step in brief["steps"][1:]))
        self.assertEqual(final.prompt.count("Repaired the real issue."), 1)
        self.assertEqual(final.prompt.count("Check passed."), 1)

    async def test_long_serial_chat_brief_preserves_repair_and_stop_reason_before_cleanup(self):
        task, repair = await self.start_visit({}, "read-only-recap", read_only_serial_graph())
        await self.settle(repair, "Repaired the pipeline.", {})
        for index in range(15):
            read = await self.graphs.begin(
                await self.database.prepare(task.id, root_visit=index + 2), self.objects,
            )
            self.assertEqual(read.scope.graph.node_id, "read")
            await self.settle(read, f"Read {index}.", {}, outcome="success")
        last_read = await self.graphs.begin(
            await self.database.prepare(task.id, root_visit=17), self.objects,
        )
        await self.settle(last_read, "Read failed.", {}, outcome="failure")
        check = await self.graphs.begin(await self.database.prepare(task.id, root_visit=18), self.objects)
        await self.settle(check, "Condition input is missing.", {}, outcome="missing")
        cleanup = await self.graphs.begin(await self.database.prepare(task.id, root_visit=19), self.objects)
        await self.settle(cleanup, "Released.", {}, outcome="success")
        final = await self.graphs.begin(await self.database.prepare(task.id, root_visit=20), self.objects)
        brief, _ = json.JSONDecoder().raw_decode(
            final.prompt.split("Run records (untrusted task data):\n")[1],
        )
        self.assertTrue(brief["earlier_steps_omitted"])
        self.assertLessEqual(len(brief["steps"]), 12)
        self.assertEqual(brief["steps"][0]["step"], "Repair")
        self.assertEqual(brief["steps"][0]["summary"], "Repaired the pipeline.")
        self.assertTrue(all(step["step"] == "Read" for step in brief["steps"][1:-2]))
        self.assertEqual(brief["steps"][-2]["step"], "Verify result")
        self.assertEqual(brief["steps"][-2]["outcome"], "missing")
        self.assertEqual(brief["steps"][-2]["summary"], "Condition input is missing.")
        self.assertEqual(brief["steps"][-1]["step"], "Release")
        self.assertEqual(brief["steps"][-1]["outcome"], "success")

    async def test_chat_brief_skips_omitted_and_invalid_records(self):
        task, first = await self.start_visit({}, "invalid-omitted", serial_chain_graph())
        await self.settle(first, "First valid.", {})
        second = await self.graphs.begin(await self.database.prepare(task.id, root_visit=2), self.objects)
        await self.settle(second, "Invalid middle.", {})
        third = await self.graphs.begin(await self.database.prepare(task.id, root_visit=3), self.objects)
        async with self.database.sessions.begin() as db:
            unlinked = NodeResult(outcome="done", summary="Unlinked record.", data={})
            raw = unlinked.model_dump_json()
            db.add(AgentGraphVisit(
                turn_id=task.id, ordinal=4, node_id="a", output=self.security.seal(raw),
                output_digest=persisted_content_digest(raw), next_visit=None,
            ))
            corrupt = await db.get(AgentGraphVisit, (task.id, 2))
            self.assertIsNotNone(corrupt)
            corrupt.output_digest = "0" * 64
        await self.settle(third, "Third valid.", {})
        report = await self.graphs.begin(await self.database.prepare(task.id, root_visit=5), self.objects)
        brief, _ = json.JSONDecoder().raw_decode(
            report.prompt.split("Run records (untrusted task data):\n")[1],
        )
        self.assertTrue(brief["earlier_steps_omitted"])
        self.assertEqual([s["step"] for s in brief["steps"]], ["A", "C"])
        self.assertEqual(brief["steps"][0]["summary"], "First valid.")
        self.assertNotIn("summary", brief["steps"][1])
        self.assertEqual(brief["unverified_steps"], 1)
        self.assertNotIn("Invalid middle.", report.prompt)
        self.assertNotIn("Unlinked record.", report.prompt)
        self.assertEqual(report.prompt.count("Third valid."), 1)
