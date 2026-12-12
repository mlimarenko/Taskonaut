"""A published fork/join graph runs through admission, handoff and completion.

The graph is authored, saved and published by an administrator, selected for a
session, admitted, and then driven through the native frontier/prepare/begin
boundary. Synthetic node results stand in for model output; no network,
provider or connector effect is involved. The left and right producers write
real files into the object store, the single join reads both back through the
graph file boundary, and the code-only outcome activates the join while the
right producer stays unavailable, so the durable frontier blocks it.
"""

import asyncio
import base64
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.automation_definitions import Timing
from cryptography.fernet import Fernet
from pydantic_ai import Conversation, ConversationTypeAdapter, RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import func, select

from taskonaut.agent import Authority, make_agent
from taskonaut.agent_graph_artifacts import receipt_identity
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    GraphArtifactOutput,
    GraphAuthorityPolicy,
    GraphEntry,
    GraphLimits,
    GraphNeed,
    ModelSelection,
    NodeLimits,
    NodeResult,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphDraft,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_runtime import NodePolicy
from taskonaut.artifacts import artifact_capability
from taskonaut.contracts import NewMessage, NewSession, RunScope
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Artifact, Base, Event, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores

MODEL = "dag-model"
SCOPE_BODY = json.dumps({"scope": "left", "ready": True})
ISSUES_BODY = json.dumps([{"id": 1, "title": "right issue"}])
TURN_LIMITS = GraphLimits(
    visits=16, transitions=16, model_steps=16, inference_requests=16,
    tool_calls=16, deadline_seconds=3600,
)


def agent(node_id, outcomes, *, outputs=(), tools=()):
    return AgentNode(
        id=node_id,
        label=node_id.title(),
        selection=ModelSelection(model=MODEL, effort=None),
        instructions=f"Run the {node_id} visit.",
        outputs=outputs,
        outcomes=outcomes,
        tools=tools,
        limits=NodeLimits(visits=4, inference_requests=8, deadline_seconds=600),
    )


def fork_join_graph():
    """`ready` starts both branches; `code-only` starts only the left one.

    The join is the revision's only terminal. It needs a declared result from
    every producer, including the right branch that `code-only` never starts.
    """
    return AgentGraphDefinition(
        id="fork-join",
        name="Fork join",
        entry_node_id="start",
        nodes=(
            agent("start", ("ready", "code-only"), outputs=("brief",)),
            agent("left", ("done",), outputs=("scope",),
                  tools=(BuiltinToolRef(name="graph_write_file"),)),
            agent("right", ("done",), outputs=("issues",),
                  tools=(BuiltinToolRef(name="graph_write_file"),)),
            agent("join", ("done",), outputs=("result",),
                  tools=(BuiltinToolRef(name="graph_read_file"),)),
        ),
        edges=(
            AgentEdge(id="ready-left", source_node_id="start", on_outcome="ready", target_node_id="left"),
            AgentEdge(id="ready-right", source_node_id="start", on_outcome="ready", target_node_id="right"),
            AgentEdge(id="code-left", source_node_id="start", on_outcome="code-only", target_node_id="left"),
            AgentEdge(id="left-join", source_node_id="left", on_outcome="done", target_node_id="join"),
            AgentEdge(id="right-join", source_node_id="right", on_outcome="done", target_node_id="join"),
            AgentEdge(id="join-end", source_node_id="join", on_outcome="done", target_node_id=None),
        ),
        artifact_outputs=(
            GraphArtifactOutput(id="brief", node_id="start", name="brief.txt", type="text"),
            GraphArtifactOutput(id="scope", node_id="left", name="scope.json", type="file"),
            GraphArtifactOutput(id="issues", node_id="right", name="issues.json", type="file"),
        ),
        needs=(
            # The join receives the entry visit's value directly and every
            # branch's declared result, including the right branch file.
            GraphNeed(node_id="join", source_node_id="start", artifact_ids=("brief",)),
            GraphNeed(node_id="join", source_node_id="left", artifact_ids=("scope",)),
            GraphNeed(node_id="join", source_node_id="right", artifact_ids=("issues",)),
        ),
        limits=TURN_LIMITS,
    )


class ForkJoinExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-dag-execution-")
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
        # The owning runtime registers the production toolsets, including
        # graph_write_file/graph_read_file, before admission pins them.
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

    async def publish(self):
        definition = fork_join_graph()
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "admin")
            draft = await self.graphs.save(definition, 0, actor, transaction=db)
            publication = await self.graphs.publish(definition.id, draft.version, actor, transaction=db)
            # Select the published revision for this session; admission then
            # resolves it without an explicit turn-level reference.
            await self.graphs.select(db, publication.graph, session_id="session")
        return publication

    async def admit(self, turn_id):
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id=turn_id, session_id="session", actor_id="admin", model=MODEL,
                status="queued", request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal(f"Prompt for {turn_id}"),
                workflow_id=f"workflow-{turn_id}", connections="[]",
            ))
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = turn_id

        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "admin")
            turn = await db.get(Turn, turn_id)
            revision, manifest, target = await self.graphs.resolve(
                db, actor, "session", None, None,
            )
            self.assertEqual(target, manifest.entry_node_id)
            await self.graphs.admit(db, turn, revision, manifest)
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope(
                "session", turn_id, "admin", MODEL,
                visibility="private", surface="web", graph=binding,
            )
            admission = await db.get(AgentGraphAdmission, turn_id)
            authority_tools = ("graph_read_file", "graph_write_file")
            policy = GraphAuthorityPolicy(
                models=(MODEL,), tools=authority_tools, grants=(),
                capability_pins=self.graphs.capability_pins(authority_tools),
                deadline=min(
                    datetime.fromisoformat(admission.deadline),
                    datetime.now(UTC) + timedelta(minutes=30),
                ),
                visits=16, transitions=16, model_steps=16, inference_requests=16,
                tool_calls=16, output_bytes=262144,
            )
            report = await self.graphs.capability_report(db, turn_id)
            self.assertEqual(
                {state.operation for state in report.capabilities},
                {"graph_read_file", "graph_write_file"},
            )
            self.assertTrue(all(state.admissible for state in report.capabilities))
            authority = await self.graphs.admit_root_authority(db, admission, scope, policy)
            self.assertEqual(
                policy.capability_pins,
                self.graphs.capability_pins(policy.tools),
            )
            turn.status = "running"
            return replace(scope, authority_id=authority.id)

    async def prepare(self, turn_id, ordinal):
        prepared = await self.database.prepare(turn_id, root_visit=ordinal)
        return await self.graphs.begin(prepared, self.objects)

    async def test_output_budget_is_pinned_independently_of_inference(self):
        definition = fork_join_graph()
        async with self.database.sessions() as db:
            actor = await db.get(User, "admin")

        async def submit(limits, expected_version):
            draft = await self.graphs.save(
                definition.model_copy(update={"limits": limits}), expected_version, actor,
            )
            publication = await self.graphs.publish(definition.id, draft.version, actor)
            session = await self.database.create_session(actor, NewSession())
            turn = await self.database.submit(
                actor, session.id, NewMessage(prompt="Run the process.", request_key="run", graph=publication.graph),
            )
            return turn, publication

        first, original = await submit(definition.limits, 0)
        async with self.database.sessions() as db:
            draft = await db.get(AgentGraphDraft, definition.id)
            version = draft.version
        second, revised = await submit(definition.limits.model_copy(update={"output_bytes": 4 * 1024**2}), version)
        self.assertNotEqual(original.digest, revised.digest)
        self.assertNotIn("output_bytes", original.definition.limits.model_dump())
        async with self.database.sessions() as db:
            for turn, expected in ((first, 100 * 1024**2), (second, 4 * 1024**2)):
                retained = await db.get(AgentGraphAuthority, self.graphs.root_authority_identity(turn.id))
                policy = GraphAuthorityPolicy.model_validate_json(retained.policy)
                self.assertEqual(policy.inference_requests, definition.limits.inference_requests)
                self.assertEqual(policy.output_bytes, expected)

    async def test_source_entry_owns_the_frontier_and_cannot_bypass_needs(self):
        timing = Timing(frequency="hourly", timezone="UTC")
        definition = fork_join_graph().model_copy(update={
            "entry_node_id": "left",
            "entries": (
                GraphEntry(id="incoming", kind="api", target_node_id="start"),
                GraphEntry(id="scheduled", kind="schedule", target_node_id="join", schedule=timing),
            ),
        })
        async with self.database.sessions() as db:
            actor = await db.get(User, "admin")
        draft = await self.graphs.save(definition, 0, actor)
        published = await self.graphs.publish(definition.id, draft.version, actor)

        async def submit(source, **options):
            session = await self.database.create_session(actor, NewSession())
            return await self.database.submit(
                actor, session.id, NewMessage(prompt="Run this step.", request_key=source, graph=published.graph),
                entry_source=source, **options,
            )

        task = await submit("api")
        self.assertEqual((await self.database.claim_next()).id, task.id)
        self.assertEqual((await self.graphs.frontier(task.id, self.objects)).ready_visits, (1,))
        first = await self.prepare(task.id, 1)
        self.assertEqual(first.scope.graph.node_id, "start")
        self.assertEqual([visit.node_id for visit in (await self.rows(task.id))[0]], ["start"])
        await self.settle(first.scope, "ready", {"brief": "Details."})
        self.assertEqual((await self.graphs.frontier(task.id, self.objects)).ready_visits, (2, 3))

        scheduled = await submit("schedule", entry_schedule=timing)
        self.assertEqual((await self.database.claim_next()).id, scheduled.id)
        with self.assertRaises(PermissionError):
            await self.prepare(scheduled.id, 1)
        blocked = await self.graphs.frontier(scheduled.id, self.objects)
        self.assertEqual((blocked.status, blocked.ready_visits), ("blocked", ()))
        self.assertIn("join", blocked.reason)
        self.assertEqual(await self.graphs.frontier(scheduled.id, self.objects), blocked)
        self.assertEqual([visit.node_id for visit in (await self.rows(scheduled.id))[0]], ["join"])

    async def settle(self, scope, outcome, data, *, artifacts=()):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode()
        return await self.graphs.complete(
            scope,
            NodeResult(
                outcome=outcome, summary=f"{scope.graph.node_id} {outcome}.",
                data=data, artifacts=artifacts,
            ),
            conversation, self.objects,
        )

    async def rows(self, turn_id):
        async with self.database.sessions() as db:
            visits = list((await db.scalars(
                select(AgentGraphVisit)
                .where(AgentGraphVisit.turn_id == turn_id)
                .order_by(AgentGraphVisit.ordinal)
            )).all())
            run = await db.get(AgentGraphRun, turn_id)
            return visits, run

    def graph_tool(self, name):
        tools = artifact_capability(self.database, self.objects).tools
        return next(tool for tool in tools if tool.__name__ == name)

    @staticmethod
    def graph_context(scope):
        return RunContext(deps=scope, model=None, usage=RunUsage())

    def tool_definition(self, name):
        definition, _owner, _digest = self.graphs.builtin_snapshot(name)
        return definition

    async def confirm_tool(self, scope, name, args):
        """Apply the worker's check_tool, retained authority and node policy."""
        definition = self.tool_definition(name)
        await Authority(self.database).check_tool(scope, name, args)
        async with self.database.sessions.begin() as db:
            await self.graphs.authorize_authority(
                db, scope, operation=name, tool_definition=definition,
            )
        self.assertTrue(await NodePolicy(self.database).permitted_tool(scope, definition))
        return definition

    async def assert_tool_refused(self, scope, name):
        definition = self.tool_definition(name)
        self.assertFalse(await NodePolicy(self.database).permitted_tool(scope, definition))
        async with self.database.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.authorize_authority(
                    db, scope, operation=name, tool_definition=definition,
                )

    async def test_published_fork_join_hands_off_and_code_only_blocks_join(self):
        await self.publish()
        definition = fork_join_graph()
        self.assertEqual(
            [(edge.source_node_id, edge.on_outcome) for edge in definition.edges
             if edge.target_node_id is None],
            [("join", "done")],
        )
        root = await self.admit("ready")

        first = await self.graphs.frontier("ready", self.objects)
        self.assertEqual((first.ready_visits, first.status), ((1,), "active"))

        start = await self.prepare("ready", 1)
        self.assertEqual((start.scope.graph.node_id, start.scope.graph.visit), ("start", 1))
        self.assertEqual(start.scope.authority_id, root.authority_id)
        # The entry declares no tool; the worker's node policy refuses a write.
        await self.assert_tool_refused(start.scope, "graph_write_file")
        start_result = NodeResult(
            outcome="ready", summary="Ready.", data={"brief": "entry brief value"},
        )
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=start.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(
            start.scope, start_result, conversation, self.objects,
        ))
        visits, run = await self.rows("ready")
        self.assertEqual([(visit.ordinal, visit.node_id) for visit in visits], [(1, "start")])
        self.assertEqual(run.transitions, 1)

        wave = await self.graphs.frontier("ready", self.objects)
        self.assertEqual((wave.ready_visits, wave.status), ((2, 3), "active"))
        self.assertEqual(await self.graphs.frontier("ready", self.objects), wave)
        visits, run = await self.rows("ready")
        self.assertEqual([(visit.ordinal, visit.node_id) for visit in visits],
                         [(1, "start"), (2, "left"), (3, "right")])
        self.assertTrue(all(visit.output_digest is None for visit in visits[1:]))

        # Both branches are prepared for dispatch before either settles.
        left = await self.prepare("ready", 2)
        right = await self.prepare("ready", 3)
        self.assertEqual((left.scope.graph.node_id, right.scope.graph.node_id), ("left", "right"))
        self.assertEqual(left.scope.authority_id, right.scope.authority_id)
        # Re-preparing an open visit reuses the same visit instead of adding one.
        self.assertEqual((await self.prepare("ready", 2)).scope.graph, left.scope.graph)
        self.assertEqual(len((await self.rows("ready"))[0]), 3)
        async with self.database.sessions() as db:
            left_policy = await self.graphs.authorize_authority(db, left.scope, model=MODEL)
            right_policy = await self.graphs.authorize_authority(db, right.scope, model=MODEL)
            self.assertEqual(left_policy, right_policy)
            root_authority = await db.get(AgentGraphAuthority, root.authority_id)
            self.assertIsNotNone(root_authority)
            self.assertIsNone(root_authority.parent_id)
            issued = GraphAuthorityPolicy.model_validate_json(root_authority.policy)
            self.assertEqual(
                set(issued.tools), {"graph_read_file", "graph_write_file"},
            )
            self.assertEqual(issued.capability_pins, self.graphs.capability_pins(issued.tools))
            self.assertEqual(await db.scalar(
                select(func.count()).select_from(AgentGraphAuthority).where(
                    AgentGraphAuthority.root_turn_id == "ready",
                ),
            ), 1)

        # Both producers write their declared file through graph_write_file,
        # after the worker's check_tool/authority/node-policy check.
        await self.confirm_tool(
            left.scope, "graph_write_file", {"output_id": "scope", "content": SCOPE_BODY},
        )
        left_file = await self.graph_tool("graph_write_file")(
            self.graph_context(left.scope), "scope", SCOPE_BODY,
        )
        await self.confirm_tool(
            right.scope, "graph_write_file", {"output_id": "issues", "content": ISSUES_BODY},
        )
        right_file = await self.graph_tool("graph_write_file")(
            self.graph_context(right.scope), "issues", ISSUES_BODY,
        )
        self.assertEqual((left_file["name"], right_file["name"]), ("scope.json", "issues.json"))
        self.assertFalse(await self.settle(
            left.scope, "done", {"scope": left_file["id"]}, artifacts=(left_file["id"],),
        ))
        # The left edge activates the join, but the right branch is still open.
        waiting = await self.graphs.frontier("ready", self.objects)
        self.assertEqual((waiting.ready_visits, waiting.status), ((3,), "active"))
        self.assertEqual(len((await self.rows("ready"))[0]), 3)

        self.assertFalse(await self.settle(
            right.scope, "done", {"issues": right_file["id"]}, artifacts=(right_file["id"],),
        ))

        join_wave = await self.graphs.frontier("ready", self.objects)
        self.assertEqual((join_wave.ready_visits, join_wave.status), ((4,), "active"))
        joining = await self.database.prepare("ready", root_visit=4)
        async with self.database.sessions() as db:
            page = await self.graphs.steps(db, "ready", after=3)
            self.assertEqual(page.steps[0].handoffs, {"brief": 1, "scope": 2, "issues": 3})
            # Lose one creation receipt after registration but before the join receives its inputs.
            receipt = await db.scalar(select(Event).where(
                Event.identity == receipt_identity("ready", 2, left_file["id"]),
            ))
            await db.delete(receipt)
            await db.flush()
            with self.assertRaisesRegex(PermissionError, "creation receipt"):
                await self.graphs.resolve_node_inputs(db, joining.scope, joining.graph_node, {}, fork_join_graph())
            unavailable = await self.graphs.steps(db, "ready", after=3)
            self.assertEqual(unavailable.steps[0].handoffs, {"brief": None, "scope": None, "issues": None})
            await db.rollback()
        join = await self.prepare("ready", 4)
        self.assertEqual((join.scope.graph.node_id, join.scope.graph.visit), ("join", 4))
        self.assertIn("entry brief value", join.prompt)
        self.assertIn(left_file["id"], join.prompt)
        self.assertIn(right_file["id"], join.prompt)

        # The consumer reads both declared producer files through graph_read_file,
        # after the same worker permission check for each invocation.
        await self.assert_tool_refused(join.scope, "graph_write_file")
        await self.confirm_tool(
            join.scope, "graph_read_file", {"artifact_id": left_file["id"]},
        )
        scope_read = await self.graph_tool("graph_read_file")(
            self.graph_context(join.scope), left_file["id"],
        )
        await self.confirm_tool(
            join.scope, "graph_read_file", {"artifact_id": right_file["id"]},
        )
        issues_read = await self.graph_tool("graph_read_file")(
            self.graph_context(join.scope), right_file["id"],
        )
        self.assertEqual(base64.b64decode(scope_read["base64"]).decode("utf-8"), SCOPE_BODY)
        self.assertEqual(base64.b64decode(issues_read["base64"]).decode("utf-8"), ISSUES_BODY)

        # The join cannot borrow another branch or an earlier visit identity.
        async with self.database.sessions() as db:
            for substituted in (
                replace(join.scope, graph=left.scope.graph),
                replace(join.scope, graph=right.scope.graph),
                replace(join.scope, graph=join.scope.graph.model_copy(update={"node_id": "left"})),
            ):
                with self.subTest(scope=substituted.graph), self.assertRaises(PermissionError):
                    await self.graphs.authorize(db, substituted)

        self.assertFalse(await self.settle(join.scope, "done", {"result": "joined"}))
        terminal = await self.graphs.frontier("ready", self.objects)
        self.assertEqual((terminal.ready_visits, terminal.status), ((), "completed"))
        visits, run = await self.rows("ready")
        self.assertEqual([(visit.ordinal, visit.node_id) for visit in visits],
                         [(1, "start"), (2, "left"), (3, "right"), (4, "join")])
        self.assertEqual(run.transitions, 4)
        self.assertEqual(run.state, "completed")
        join_output = NodeResult.model_validate_json(self.security.unseal(visits[-1].output))
        self.assertEqual(join_output.data["result"], "joined")
        # A repeated terminal frontier adds no visit or transition.
        self.assertEqual(await self.graphs.frontier("ready", self.objects), terminal)
        self.assertEqual(
            [(visit.ordinal, visit.node_id, visit.output_digest)
             for visit in (await self.rows("ready"))[0]],
            [(visit.ordinal, visit.node_id, visit.output_digest) for visit in visits],
        )

        # `code-only` starts only the left branch. Its transition activates the
        # join, which still needs the right branch's issues file.
        await self.admit("code-only")
        code_first = await self.graphs.frontier("code-only", self.objects)
        self.assertEqual(code_first.ready_visits, (1,))
        code_start = await self.prepare("code-only", 1)
        code_start_result = NodeResult(
            outcome="code-only", summary="Code only.", data={"brief": "code-only brief"},
        )
        code_conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=code_start.scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(
            code_start.scope, code_start_result, code_conversation, self.objects,
        ))
        code_left_wave = await self.graphs.frontier("code-only", self.objects)
        self.assertEqual(code_left_wave.ready_visits, (2,))
        code_left = await self.prepare("code-only", 2)
        await self.confirm_tool(
            code_left.scope, "graph_write_file",
            {"output_id": "scope", "content": SCOPE_BODY},
        )
        code_scope = await self.graph_tool("graph_write_file")(
            self.graph_context(code_left.scope), "scope", SCOPE_BODY,
        )
        self.assertFalse(await self.settle(
            code_left.scope, "done", {"scope": code_scope["id"]}, artifacts=(code_scope["id"],),
        ))

        blocked = await self.graphs.frontier("code-only", self.objects)
        self.assertEqual((blocked.ready_visits, blocked.status), ((), "blocked"))
        self.assertIn("join", blocked.reason)
        self.assertIn("right", blocked.reason)
        code_visits, code_run = await self.rows("code-only")
        self.assertEqual([(visit.ordinal, visit.node_id) for visit in code_visits],
                         [(1, "start"), (2, "left")])
        self.assertEqual(code_run.state, "blocked")
        self.assertEqual(code_run.transitions, 2)

        async with self.database.sessions() as db:
            code_artifacts = list((await db.scalars(
                select(Artifact).where(Artifact.turn_id == "code-only"),
            )).all())
            code_events = await db.scalar(
                select(func.count()).select_from(Event).where(
                    Event.turn_id == "code-only", Event.kind == "graph_artifact_creation",
                ),
            )
        self.assertEqual([artifact.name for artifact in code_artifacts], ["scope.json"])
        self.assertEqual(code_events, 1)

        # A repeated frontier keeps the same blocked run and adds no effect.
        again = await self.graphs.frontier("code-only", self.objects)
        self.assertEqual(again, blocked)
        code_visits_again, code_run_again = await self.rows("code-only")
        self.assertEqual(
            [(visit.ordinal, visit.node_id) for visit in code_visits_again],
            [(1, "start"), (2, "left")],
        )
        self.assertEqual(code_run_again.transitions, 2)
        self.assertEqual(code_run_again.state, "blocked")
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(
                select(func.count()).select_from(Artifact).where(Artifact.turn_id == "code-only"),
            ), 1)
            self.assertEqual(await db.scalar(
                select(func.count()).select_from(Event).where(
                    Event.turn_id == "code-only", Event.kind == "graph_artifact_creation",
                ),
            ), 1)


if __name__ == "__main__":
    unittest.main()
