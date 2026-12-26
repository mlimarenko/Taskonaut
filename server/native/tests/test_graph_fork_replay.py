"""Tests for immutable fork/replay of finite agent graph runs."""

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    DeterministicNode,
    GraphAuthorityPolicy,
    GraphLimits,
    GraphNeed,
    ModelSelection,
    NodeResult,
    WorkspaceCommandSpec,
    WorkspaceNode,
    persisted_content_digest,
)
from taskonaut.agent_graph_fork import FORK_ORIGIN_KIND, GraphForkReceipt, fork_run
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphClosure,
    AgentGraphDraft,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Event, Session, Turn, User, now
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
from taskonaut.security import Security
from taskonaut.settings import Settings

TEST_MODEL = "synthetic-fork-model"


def _build_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        product_mode="standalone",
        database_schema="",
        default_model=TEST_MODEL,
        model_routes=[
            InferenceRoute(
                alias=TEST_MODEL,
                model=TEST_MODEL,
                transport="litellm",
            ),
        ],
    )
    settings.provision_models([TEST_MODEL])
    return settings


def _serial_definition(
    *,
    middle_node=None,
    last_node=None,
    extra_edges: tuple[AgentEdge, ...] = (),
) -> AgentGraphDefinition:
    node_a = AgentNode(
        id="step_a",
        label="Step A",
        outcomes=("done",),
        selection=ModelSelection(model=TEST_MODEL),
        tools=(BuiltinToolRef(name="read_file"),),
    )
    node_b = middle_node or AgentNode(
        id="step_b",
        label="Step B",
        outcomes=("done",),
        selection=ModelSelection(model=TEST_MODEL),
        tools=(BuiltinToolRef(name="read_file"),),
    )
    node_c = last_node or AgentNode(
        id="step_c",
        label="Step C",
        outcomes=("done",),
        selection=ModelSelection(model=TEST_MODEL),
        tools=(BuiltinToolRef(name="read_file"),),
    )
    return AgentGraphDefinition(
        id="serial-fork",
        name="Serial Fork",
        entry_node_id="step_a",
        limits=GraphLimits(visits=16, transitions=16),
        nodes=(node_a, node_b, node_c),
        edges=(
            AgentEdge(id="e1", source_node_id="step_a", on_outcome="done", target_node_id="step_b"),
            AgentEdge(id="e2", source_node_id="step_b", on_outcome="done", target_node_id="step_c"),
            AgentEdge(id="e3", source_node_id="step_c", on_outcome="done", target_node_id=None),
            *extra_edges,
        ),
    )


def _dag_definition() -> AgentGraphDefinition:
    def _cond(node_id: str) -> ConditionNode:
        return ConditionNode(
            id=node_id,
            label=node_id,
            predicate="1 == 1",
            outcomes=("ok", "stop", "missing", "error"),
            true_outcome="ok",
            false_outcome="stop",
            missing_outcome="missing",
            error_outcome="error",
        )

    nodes = (_cond("start"), _cond("branch_a"), _cond("branch_b"), _cond("join"))
    fail_edges = tuple(
        AgentEdge(id=f"{node.id}_{outcome}", source_node_id=node.id, on_outcome=outcome, target_node_id=None)
        for node in nodes
        for outcome in ("stop", "missing", "error")
    )
    return AgentGraphDefinition(
        id="dag-fork",
        name="DAG Fork",
        entry_node_id="start",
        limits=GraphLimits(visits=16, transitions=16),
        nodes=nodes,
        edges=(
            AgentEdge(id="sa", source_node_id="start", on_outcome="ok", target_node_id="branch_a"),
            AgentEdge(id="sb", source_node_id="start", on_outcome="ok", target_node_id="branch_b"),
            AgentEdge(id="aj", source_node_id="branch_a", on_outcome="ok", target_node_id="join"),
            AgentEdge(id="bj", source_node_id="branch_b", on_outcome="ok", target_node_id="join"),
            AgentEdge(id="je", source_node_id="join", on_outcome="ok", target_node_id=None),
            *fail_edges,
        ),
        needs=(
            GraphNeed(node_id="branch_a", source_node_id="start"),
            GraphNeed(node_id="branch_b", source_node_id="start"),
            GraphNeed(node_id="join", source_node_id="branch_a"),
            GraphNeed(node_id="join", source_node_id="branch_b"),
        ),
    )


class GraphForkReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        settings = _build_settings(self.tmp_path)
        self.security = Security(Fernet.generate_key())
        self.database = Database(settings, self.security)
        toolset = FunctionToolset(id="builtins")

        def read_file(path: str) -> str:
            return path

        def write_file(path: str, content: str) -> str:
            return path

        toolset.add_function(read_file)
        toolset.add_function(write_file)
        self.database.graphs.native_toolsets = (toolset,)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            self.owner = User(
                id="user-owner", username="owner", display_name="Owner",
                password="x", role="member", enabled=True,
            )
            self.other = User(
                id="user-other", username="other", display_name="Other",
                password="x", role="member", enabled=True,
            )
            self.admin = User(
                id="user-admin", username="admin", display_name="Admin",
                password="x", role="admin", enabled=True,
            )
            db.add_all([self.owner, self.other, self.admin])

    async def asyncTearDown(self) -> None:
        await self.database.close()
        self._tmp.cleanup()

    async def _seed_run(
        self,
        definition: AgentGraphDefinition,
        visits: list[tuple[int, str, str | None, int | None]],
        *,
        visibility: str = "shared",
        actor: User | None = None,
        with_closure: bool = False,
        corrupt_digest_ordinal: int | None = None,
        missing_conv_ordinal: int | None = None,
        unsettled_ordinal: int | None = None,
    ) -> tuple[str, str]:
        owner = actor or self.owner
        async with self.database.sessions.begin() as db:
            session = Session(
                owner_id=owner.id,
                title="Fork test",
                visibility=visibility,
                surface="web",
                model=TEST_MODEL,
            )
            db.add(session)
            await db.flush()

            draft = await db.get(AgentGraphDraft, definition.id)
            if draft is None:
                draft = AgentGraphDraft(
                    id=definition.id,
                    version=1,
                    document=AgentGraphDraft.encode(
                        definition.model_dump_json(),
                        {"owner_id": owner.id, "last_editor_id": owner.id, "visibility": visibility},
                    ),
                    published_revision=1,
                )
                db.add(draft)

            created_at = now()
            turn = Turn(
                session_id=session.id,
                actor_id=owner.id,
                request_key=f"seed-{definition.id}-{session.id}",
                request_fingerprint="a" * 64,
                prompt=self.database.security.seal("hello"),
                model=TEST_MODEL,
                status="completed",
                connections="[]",
                workflow_id=f"turn-{session.id}",
                created_at=created_at,
            )
            db.add(turn)
            await db.flush()

            routes = self.database.graphs.route_pins(definition)
            manifest_digest = self.database.graphs.manifest_digest(definition, routes)
            deadline = (datetime.fromisoformat(created_at) + timedelta(seconds=definition.limits.deadline_seconds)).isoformat()
            admission = AgentGraphAdmission(
                turn_id=turn.id,
                root_turn_id=turn.id,
                graph_id=definition.id,
                revision=1,
                revision_digest="b" * 64,
                manifest=definition.model_dump_json(),
                routes=routes,
                manifest_digest=manifest_digest,
                deadline=deadline,
            )
            db.add(admission)
            await db.flush()

            if with_closure:
                child_model = AgentGraphDefinition(
                    id="dep-child",
                    name="Child Dep",
                    entry_node_id="only",
                    nodes=(
                        AgentNode(
                            id="only",
                            label="Only",
                            outcomes=("done",),
                            selection=ModelSelection(model=TEST_MODEL),
                        ),
                    ),
                    edges=(AgentEdge(id="end", source_node_id="only", on_outcome="done", target_node_id=None),),
                )
                child_raw = json.loads(child_model.model_dump_json())
                dep_def = json.dumps(child_raw, sort_keys=True, separators=(",", ":"))
                dep_digest = hashlib.sha256(dep_def.encode()).hexdigest()
                dep_routes = self.database.graphs.route_pins(child_model)
                rev_digest = "c" * 64
                closure_digest = hashlib.sha256(
                    json.dumps([["dep-child", 1, rev_digest, dep_digest, 1]], separators=(",", ":")).encode()
                ).hexdigest()
                db.add(AgentGraphClosure(
                    turn_id=turn.id,
                    graph_id="dep-child",
                    revision=1,
                    revision_digest=rev_digest,
                    definition_digest=dep_digest,
                    depth=1,
                    definition=dep_def,
                    routes=dep_routes,
                    closure_digest=closure_digest,
                ))
                await db.flush()

            last_ordinal, last_node = visits[-1][0], visits[-1][1]
            db.add(AgentGraphRun(
                turn_id=turn.id,
                node_id=last_node,
                visit=last_ordinal,
                transitions=max(0, len(visits) - 1),
                state="completed",
            ))
            await db.flush()

            for ordinal, node_id, outcome, next_visit in visits:
                if ordinal == unsettled_ordinal:
                    output = None
                    digest = None
                    conv_ref = None
                else:
                    result = NodeResult(outcome=outcome or "done", summary=f"Result for {node_id}")
                    raw = result.model_dump_json()
                    output = self.database.security.seal(raw)
                    digest = "0" * 64 if ordinal == corrupt_digest_ordinal else persisted_content_digest(raw)
                    conv_ref = None if ordinal == missing_conv_ordinal else f"conv/{turn.id}/{ordinal}"
                db.add(AgentGraphVisit(
                    turn_id=turn.id,
                    ordinal=ordinal,
                    node_id=node_id,
                    started_at=created_at,
                    output_digest=digest,
                    output=output,
                    conversation_ref=conv_ref,
                    next_visit=next_visit,
                ))
                db.add(Event(
                    session_id=session.id,
                    turn_id=turn.id,
                    kind="graph_visit",
                    identity=f"graph_visit:{turn.id}:{ordinal}",
                    content=self.database.security.seal({"run_id": f"{turn.id}:visit:{ordinal}"}),
                ))

            policy = GraphAuthorityPolicy(
                models=(TEST_MODEL,),
                tools=("read_file",),
                capability_pins=self.database.graphs.capability_pins(("read_file",)),
                grants=(),
                deadline=datetime.fromisoformat(deadline),
                visits=definition.limits.visits,
                transitions=definition.limits.transitions,
                model_steps=definition.limits.model_steps,
                inference_requests=definition.limits.inference_requests,
                tool_calls=definition.limits.tool_calls,
                output_bytes=definition.limits.retained_output_bytes(),
            )
            db.add(AgentGraphAuthority(
                id=self.database.graphs.root_authority_identity(turn.id),
                root_turn_id=turn.id,
                parent_id=None,
                child_key="root",
                scope_digest="d" * 64,
                manifest_digest=manifest_digest,
                policy=policy.model_dump_json(),
            ))
            return session.id, turn.id

    async def test_serial_prefix_cloning_and_immutability_triggers(self) -> None:
        definition = _serial_definition()
        session_id, source_turn_id = await self._seed_run(
            definition,
            [
                (1, "step_a", "done", 2),
                (2, "step_b", "done", 3),
                (3, "step_c", "done", None),
            ],
            with_closure=True,
        )

        async with self.database.sessions.begin() as db:
            receipt = await fork_run(
                self.database.graphs,
                db,
                self.owner,
                source_turn_id,
                target_node_id="step_b",
                override_inputs={"hint": "retry carefully"},
                request_key="fork-req-1",
            )

        self.assertIsInstance(receipt, GraphForkReceipt)
        self.assertFalse(receipt.reused)
        self.assertEqual(receipt.source_turn_id, source_turn_id)
        self.assertEqual(receipt.session_id, session_id)
        self.assertEqual(receipt.target_node_id, "step_b")
        self.assertEqual(receipt.fork_ordinal, 2)
        self.assertEqual(receipt.open_ordinal, 2)
        self.assertEqual(receipt.copied_visits, (1,))
        self.assertIsNotNone(receipt.override_inputs_digest)
        self.assertEqual(receipt.request_key, "fork-req-1")
        self.assertNotEqual(receipt.new_turn_id, source_turn_id)

        async with self.database.sessions() as db:
            new_turn = await db.get(Turn, receipt.new_turn_id)
            assert new_turn is not None
            self.assertEqual(new_turn.status, "queued")
            self.assertEqual(new_turn.parent_turn, source_turn_id)

            source_adm = await db.get(AgentGraphAdmission, source_turn_id)
            new_adm = await db.get(AgentGraphAdmission, receipt.new_turn_id)
            assert source_adm is not None and new_adm is not None
            self.assertEqual(new_adm.root_turn_id, receipt.new_turn_id)
            self.assertEqual(new_adm.manifest_digest, source_adm.manifest_digest)
            self.assertEqual(new_adm.manifest, source_adm.manifest)

            new_closure = list(await db.scalars(
                select(AgentGraphClosure).where(AgentGraphClosure.turn_id == receipt.new_turn_id)
            ))
            self.assertEqual(len(new_closure), 1)
            self.assertEqual(new_closure[0].graph_id, "dep-child")

            source_auth = await db.get(AgentGraphAuthority, AgentGraphs.root_authority_identity(source_turn_id))
            new_auth = await db.get(AgentGraphAuthority, AgentGraphs.root_authority_identity(receipt.new_turn_id))
            assert source_auth is not None and new_auth is not None
            self.assertNotEqual(source_auth.id, new_auth.id)
            self.assertEqual(new_auth.root_turn_id, receipt.new_turn_id)

            new_run = await db.get(AgentGraphRun, receipt.new_turn_id)
            assert new_run is not None
            self.assertEqual(new_run.node_id, "step_b")
            self.assertEqual(new_run.visit, 2)
            self.assertEqual(new_run.state, "active")

            new_visits = list(await db.scalars(
                select(AgentGraphVisit)
                .where(AgentGraphVisit.turn_id == receipt.new_turn_id)
                .order_by(AgentGraphVisit.ordinal)
            ))
            self.assertEqual([v.ordinal for v in new_visits], [1, 2])
            self.assertEqual(new_visits[0].node_id, "step_a")
            self.assertEqual(new_visits[0].conversation_ref, f"conv/{source_turn_id}/1")
            self.assertIsNotNone(new_visits[0].output_digest)
            self.assertEqual(new_visits[0].next_visit, 2)
            # Fresh open visit at target_node_id
            self.assertEqual(new_visits[1].node_id, "step_b")
            self.assertIsNone(new_visits[1].output_digest)
            self.assertIsNone(new_visits[1].conversation_ref)

            # Dispatcher binding works for the new open visit
            binding, node = await self.database.graphs.binding(
                db, receipt.new_turn_id, root_visit=2, dispatch_receipt=True,
            )
            self.assertEqual(binding.node_id, "step_b")
            self.assertEqual(node.id, "step_b")

            # Provenance event recorded
            origin = await db.scalar(select(Event).where(
                Event.turn_id == receipt.new_turn_id,
                Event.kind == FORK_ORIGIN_KIND,
            ))
            assert origin is not None
            payload = json.loads(self.database.security.unseal(origin.content))
            self.assertEqual(payload["source_turn_id"], source_turn_id)
            self.assertEqual(payload["copied_visits"], [1])
            self.assertEqual(payload["override_inputs"], {"hint": "retry carefully"})

        # Verify SQLite immutability triggers remain intact
        async with self.database.sessions.begin() as db:
            with self.assertRaises(IntegrityError):
                await db.execute(
                    text("UPDATE taskonaut_agent_graph_admissions SET revision = 99 WHERE turn_id = :id"),
                    {"id": source_turn_id},
                )

    async def test_dag_ancestor_cloning_excludes_descendants(self) -> None:
        definition = _dag_definition()
        _, source_turn_id = await self._seed_run(
            definition,
            [
                (1, "start", "ok", 2),
                (2, "branch_a", "ok", 3),
                (3, "branch_b", "ok", 4),
                (4, "join", "ok", None),
            ],
        )

        # Fork at branch_a: ancestor closure = {start, branch_a}, minus descendants(branch_a)={branch_a, join} -> {start}
        async with self.database.sessions.begin() as db:
            receipt_a = await fork_run(
                self.database.graphs, db, self.owner, source_turn_id, target_node_id="branch_a",
            )
        self.assertEqual(receipt_a.copied_visits, (1,))
        self.assertEqual(receipt_a.open_ordinal, 2)

        # Fork at join: ancestor closure = {start, branch_a, branch_b, join}, minus {join} -> {start, branch_a, branch_b}
        async with self.database.sessions.begin() as db:
            receipt_j = await fork_run(
                self.database.graphs, db, self.owner, source_turn_id, target_node_id="join",
            )
        self.assertEqual(receipt_j.copied_visits, (1, 2, 3))
        self.assertEqual(receipt_j.open_ordinal, 4)

    async def test_unreplayable_external_write_refused_in_tail_only(self) -> None:
        # Case 1: WorkspaceNode in tail
        workspace = RunnerIdentity(
            runner_id="test",
            scope=RunnerScope(actor_id=self.owner.id, workspace_key="e" * 64),
            image="test@sha256:" + "b" * 64,
            source_sha="c" * 40,
            storage_id="store",
            helpers_sha256="d" * 64,
        )
        ws_def = _serial_definition(
            middle_node=WorkspaceNode(
                id="step_b",
                label="Workspace Write",
                workspace=workspace,
                remote_inference=False,
                command=WorkspaceCommandSpec(argv=("/bin/true",), timeout_seconds=1, max_output_bytes=1024),
                outcomes=("done", "failure", "timeout", "output_limit"),
                success_outcome="done",
            ),
            extra_edges=tuple(
                AgentEdge(id=f"ws_{o}", source_node_id="step_b", on_outcome=o, target_node_id=None)
                for o in ("failure", "timeout", "output_limit")
            ),
        )
        _, ws_turn_id = await self._seed_run(
            ws_def,
            [(1, "step_a", "done", 2), (2, "step_b", "done", 3), (3, "step_c", "done", None)],
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, ws_turn_id, target_node_id="step_a")
        self.assertEqual(ctx.exception.status_code, 409)

        # Forking AFTER the WorkspaceNode (step_b in preserved prefix, step_c read-only) succeeds
        async with self.database.sessions.begin() as db:
            ok_receipt = await fork_run(self.database.graphs, db, self.owner, ws_turn_id, target_node_id="step_c")
        self.assertEqual(ok_receipt.copied_visits, (1, 2))

        # Case 2: DeterministicNode write op in tail
        det_def = _serial_definition(
            middle_node=DeterministicNode(
                id="step_b",
                label="Create Commit",
                operation="gitlab_create_commit",
                grant_id="g1",
                outcomes=("done", "error"),
                success_outcome="done",
                error_outcome="error",
            ),
            extra_edges=(
                AgentEdge(id="det_err", source_node_id="step_b", on_outcome="error", target_node_id=None),
            ),
        )
        _, det_turn_id = await self._seed_run(
            det_def,
            [(1, "step_a", "done", 2), (2, "step_b", "done", 3), (3, "step_c", "done", None)],
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, det_turn_id, target_node_id="step_b")
        self.assertEqual(ctx.exception.status_code, 409)

        # Case 3: AgentNode with write builtin in tail
        write_def = _serial_definition(
            middle_node=AgentNode(
                id="step_b",
                label="File Writer",
                outcomes=("done",),
                selection=ModelSelection(model=TEST_MODEL),
                tools=(BuiltinToolRef(name="write_file"),),
            ),
        )
        _, write_turn_id = await self._seed_run(
            write_def,
            [(1, "step_a", "done", 2), (2, "step_b", "done", 3), (3, "step_c", "done", None)],
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, write_turn_id, target_node_id="step_b")
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_prefix_integrity_checks(self) -> None:
        definition = _serial_definition()
        _, bad_digest_turn = await self._seed_run(
            definition,
            [(1, "step_a", "done", 2), (2, "step_b", "done", None)],
            corrupt_digest_ordinal=1,
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, bad_digest_turn, target_node_id="step_b")
        self.assertEqual(ctx.exception.status_code, 409)

        _, missing_conv_turn = await self._seed_run(
            definition,
            [(1, "step_a", "done", 2), (2, "step_b", "done", None)],
            missing_conv_ordinal=1,
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, missing_conv_turn, target_node_id="step_b")
        self.assertEqual(ctx.exception.status_code, 409)

        _, unsettled_turn = await self._seed_run(
            definition,
            [(1, "step_a", "done", 2), (2, "step_b", "done", None)],
            unsettled_ordinal=1,
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(self.database.graphs, db, self.owner, unsettled_turn, target_node_id="step_b")
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_idempotent_request_key(self) -> None:
        definition = _serial_definition()
        _, source_turn_id = await self._seed_run(
            definition,
            [(1, "step_a", "done", 2), (2, "step_b", "done", 3), (3, "step_c", "done", None)],
        )
        async with self.database.sessions.begin() as db:
            first = await fork_run(
                self.database.graphs, db, self.owner, source_turn_id,
                target_node_id="step_b", override_inputs={"k": 1}, request_key="idem-1",
            )
        async with self.database.sessions.begin() as db:
            second = await fork_run(
                self.database.graphs, db, self.owner, source_turn_id,
                target_node_id="step_b", override_inputs={"k": 1}, request_key="idem-1",
            )
        self.assertFalse(first.reused)
        self.assertTrue(second.reused)
        self.assertEqual(first.new_turn_id, second.new_turn_id)

        # Same request_key with different params must be refused
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(
                    self.database.graphs, db, self.owner, source_turn_id,
                    target_node_id="step_c", override_inputs={"k": 1}, request_key="idem-1",
                )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_non_owner_refused_and_admin_allowed(self) -> None:
        definition = _serial_definition()
        _, shared_turn_id = await self._seed_run(
            definition,
            [(1, "step_a", "done", 2), (2, "step_b", "done", None)],
            visibility="shared",
        )
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await fork_run(
                    self.database.graphs, db, self.other, shared_turn_id, target_node_id="step_b",
                )
        self.assertEqual(ctx.exception.status_code, 403)

        # Admin can fork another user's run
        async with self.database.sessions.begin() as db:
            admin_receipt = await fork_run(
                self.database.graphs, db, self.admin, shared_turn_id, target_node_id="step_b",
            )
        self.assertEqual(admin_receipt.target_node_id, "step_b")



