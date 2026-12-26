"""Durable graph visits are paged with explicit coverage, never reconstructed."""

import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.context_contracts import (
    ContextCoverage,
    ContextRequirements,
    ContextUsage,
    FacetReceipt,
    SourceIdentity,
    SourceRevision,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DeterministicNode,
    GraphReference,
    GraphWaitProgress,
    SubworkflowPlan,
    WaitNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.context.contracts import CaptureRef, ContextEvidence, ContextManifest
from taskonaut.context.preparation import MANIFEST_PREFIX
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Artifact, Effect, Event, Turn
from taskonaut.work_progress import confirm_tool_provenance


def definition():
    return AgentGraphDefinition(
        id="graph", name="Graph", entry_node_id="agent",
        nodes=(AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model="test", effort=None),
            outcomes=("done",),
        ),),
        edges=(AgentEdge(id="edge", source_node_id="agent", on_outcome="done", target_node_id=None),),
    )


def context_requirements():
    limits = {"requests": 10, "pages": 10, "items": 10, "bytes": 100000, "seconds": 60}
    return ContextRequirements.model_validate({
        "facets": [{
            "name": "file", "operation": "gitlab_repository_file",
            "arguments": {"project_id": "9876", "file_path": "readme.txt", "ref": "main"},
            "required": True, "max_age_seconds": 300, "refresh": "input", "limits": limits,
        }],
        "limits": limits, "native_input_bytes": 100000,
    })


def context_manifest(input_id, revision):
    """One complete retained manifest with a single observed facet revision."""
    usage = ContextUsage(requests=1, pages=1, items=1, wire_bytes=8, seconds=1)
    return ContextManifest(
        turn_id="turn", session_id="session", actor_id="actor", actor_auth_version=0,
        scope_fingerprint="c" * 64, input_id=input_id, boundary="input",
        requirements=context_requirements(),
        evidence=(ContextEvidence(
            capture=CaptureRef(turn_id="turn", run_id="turn:visit:1", call_id="visit_1",
                               capture_id="capture", digest=revision * 64),
            bytes=1,
            observation=FacetReceipt(
                facet="file", operation="gitlab_repository_file",
                selected=SourceIdentity(provider="gitlab", resource_type="file", id="9876:readme.txt"),
                observed=(), revisions=(SourceRevision(kind="commit", value=revision * 40),),
                started_at=datetime(2026, 1, 1, tzinfo=UTC),
                finished_at=datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
                coverage=ContextCoverage(state="complete", scope=("file",)), gaps=(), usage=usage,
            ),
            authority={},
        ),),
        gaps=(), usage=usage, status="complete",
    )


def manifest_objects(seeded):
    """A read-only object store over the seeded manifest bytes."""
    stored = {row.digest: raw for row, raw in seeded}

    class Objects:
        async def get(self, digest):
            return stored[digest]

    return Objects()


class StepProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (Turn.__table__, AgentGraphAdmission.__table__, AgentGraphRun.__table__,
                          AgentGraphVisit.__table__, AgentGraphReservation.__table__,
                          AgentGraphAuthority.__table__, Effect.__table__, Artifact.__table__,
                          Event.__table__, InferenceUsage.__table__):
                await connection.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(
            authority_identity=("test", "test", "litellm", None, ("admin", "member")),
            protocol="responses", decision_bound=None,
        )
        self.graphs = AgentGraphs(SimpleNamespace(
            product_mode="standalone",
            settings=SimpleNamespace(route_for=lambda _alias: self.route),
            security=SimpleNamespace(unseal=lambda value: value),
        ))
        manifest = definition()
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test", status="completed",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="agent", visit=2, transitions=1, state="completed"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="agent",
                                   started_at="2026-01-01T00:00:00+00:00", output_digest="b" * 64,
                                   conversation_ref="conversation-1", next_visit=2))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=2, node_id="agent",
                                   started_at="2026-01-01T00:01:00+00:00"))
            db.add(AgentGraphReservation(id="model-1", turn_id="turn", visit=1, kind="model", identity="m1"))
            db.add(AgentGraphReservation(id="tool-1", turn_id="turn", visit=1, kind="tool", identity="t1"))
            db.add(AgentGraphReservation(id="tool-2", turn_id="turn", visit=1, kind="tool", identity="t2"))
            db.add(AgentGraphReservation(id="model-2", turn_id="turn", visit=2, kind="model", identity="m2"))
            db.add(InferenceUsage(
                id="usage-1", request_key="usage-1", session_id="session", turn_id="turn", actor_id="actor",
                model="test", provider_scope="scope", created_at="2026-01-01T00:00:01+00:00",
                status="completed", cost_status="actual", cost_usd="0.001", input_tokens=10, output_tokens=5,
                graph_run_id="turn", graph_visit=1,
            ))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_failed_turn_reports_its_own_responses_across_visits_without_using_selected_model(self):
        from taskonaut.api_views import TurnFailureDetails
        from taskonaut.failure_diagnostics import failure_details

        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.error = "failed", "Run stopped"
            first = await db.get(InferenceUsage, "usage-1")
            first.operation, first.response_model = "inference", "first"
            for name, actor in (("second", "actor"), ("private", "other")):
                db.add(InferenceUsage(
                    id=name, request_key=name, session_id="session", turn_id="turn", actor_id=actor,
                    model="requested", response_model=name, operation="inference", provider_scope="scope",
                    created_at="2026-01-01T00:01:01+00:00", graph_visit=2, status="interrupted",
                    input_tokens=8, output_tokens=7, reasoning_tokens=7,
                ))
            for state in ("confirmed", "failed", "not_dispatched"):
                db.add(Effect(id=state, session_id="session", turn_id="turn", actor_id="actor",
                              tool_name="external", arguments="{}", fingerprint="f", state=state))
        runtime = SimpleNamespace(database=SimpleNamespace(sessions=self.sessions), settings=SimpleNamespace(
            model_routes=[SimpleNamespace(model=name) for name in ("first", "second", "private", "echo")],
        ))
        with patch("taskonaut.failure_diagnostics.progress_secrets", return_value=[]), \
                patch("taskonaut.failure_diagnostics.latest_turn_snapshot", return_value=None):
            details = TurnFailureDetails.model_validate(await failure_details(runtime, turn))
        self.assertEqual(details.models, ["first", "second"])
        self.assertEqual(details.usage.model_dump(), {"requests": 2, "input_tokens": 18, "output_tokens": 12})
        self.assertTrue(details.reasoning_only)
        self.assertEqual((details.confirmed_actions, details.unverified_actions), (1, 1))
        self.assertEqual((details.completed_steps, details.completed_tool_calls), (1, 0))
        self.assertEqual(details.last_completed_step, "Agent")

        async with self.sessions.begin() as db:
            for name, response in (("orphan", None), ("refusal", "arbitrary provider text"), ("echo", "echo")):
                db.add(InferenceUsage(
                    id=name, request_key=name, session_id="session", turn_id="turn", actor_id="actor",
                    model="requested", response_model=response, operation="inference", provider_scope="scope",
                    created_at="2026-01-01T00:02:01+00:00", graph_visit=2,
                    status="interrupted" if response is None else "failed",
                    output_tokens=2 if name == "refusal" else None,
                ))
        with patch("taskonaut.failure_diagnostics.progress_secrets", return_value=[]), \
                patch("taskonaut.failure_diagnostics.latest_turn_snapshot", return_value=None):
            details = TurnFailureDetails.model_validate(await failure_details(runtime, turn))
        self.assertNotIn("arbitrary provider text", details.model_dump_json())
        self.assertEqual(details.models, ["first", "second"])
        self.assertEqual(details.usage.model_dump(), {
            "requests": 3, "input_tokens": 18, "output_tokens": 14, "partial_tokens": True,
        })
        self.assertFalse(details.reasoning_only)

    async def test_failed_turn_summarizes_completed_work_without_internal_node_ids(self):
        from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

        from taskonaut.api_views import TurnFailureDetails
        from taskonaut.failure_diagnostics import failure_details

        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.error = "failed", "Run stopped"
            turn2 = Turn(
                id="turn-2", session_id="session", actor_id="actor", request_key="turn-2",
                request_fingerprint="f", prompt="fixture", model="test", status="failed",
                workflow_id="taskonaut-turn-turn-2", error="Run stopped",
                created_at="2026-01-01T00:00:00+00:00", finished_at="2026-01-01T00:01:00+00:00",
            )
            db.add(turn2)
            db.add(AgentGraphAdmission(
                turn_id="turn-2", root_turn_id="turn-2", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=json.dumps({"nodes": [{"id": "internal-node-id"}]}),
                routes="{}", manifest_digest="b" * 64,
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn-2", node_id="internal-node-id", visit=2, transitions=1, state="failed"))
            db.add(AgentGraphVisit(turn_id="turn-2", ordinal=1, node_id="internal-node-id",
                                   started_at="2026-01-01T00:00:00+00:00", output_digest="c" * 64))
        snapshot = SimpleNamespace(messages=[
            ModelResponse(parts=[ToolCallPart("search", {"q": "x"}, tool_call_id="done")], run_id="turn"),
            ModelRequest(parts=[ToolReturnPart("search", "ok", tool_call_id="done")]),
            ModelResponse(parts=[ToolCallPart("read_file", {"path": "x"}, tool_call_id="pending")], run_id="turn"),
        ])
        runtime = SimpleNamespace(
            database=SimpleNamespace(sessions=self.sessions),
            settings=SimpleNamespace(model_routes=[]),
        )
        with patch("taskonaut.failure_diagnostics.progress_secrets", return_value=[]), \
                patch("taskonaut.failure_diagnostics.latest_turn_snapshot", return_value=snapshot):
            details = TurnFailureDetails.model_validate(await failure_details(runtime, turn))
        self.assertEqual((details.completed_steps, details.completed_tool_calls), (1, 1))
        self.assertEqual(details.last_completed_step, "Agent")

        with patch("taskonaut.failure_diagnostics.progress_secrets", return_value=[]), \
                patch("taskonaut.failure_diagnostics.latest_turn_snapshot", return_value=None):
            unlabeled = TurnFailureDetails.model_validate(await failure_details(runtime, turn2))
        self.assertEqual(unlabeled.completed_steps, 1)
        self.assertIsNone(unlabeled.last_completed_step)
        self.assertNotIn("internal-node-id", unlabeled.model_dump_json())

    async def test_retired_piping_launch_receipt_remains_visible_to_its_requester(self):
        from taskonaut.connections import scoped_operation_name
        from taskonaut.connector_effects import RETIRED_PIPING_LAUNCH, ConnectorBinding, ConnectorEvidence
        from taskonaut.contracts import RunScope

        node = DeterministicNode(id="launch", label="Launch", outcomes=("success",),
                                 operation=RETIRED_PIPING_LAUNCH, grant_id="historical-grant")
        manifest = AgentGraphDefinition(
            id="history", name="History", entry_node_id=node.id, nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="success", target_node_id=None),),
        )
        turn = "retired"
        routes = self.graphs.route_pins(manifest)
        admitted = AgentGraphAdmission(
            turn_id=turn, root_turn_id=turn, graph_id=manifest.id, revision=1, revision_digest="a" * 64,
            manifest=manifest.model_dump_json(), routes=routes, manifest_digest=self.graphs.manifest_digest(manifest, routes),
            deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        scope = RunScope("session", turn, "actor", "test", [], "private", "web",
                         graph=self.graphs.pin(admitted, node, 1), authority_id="retired-authority")
        binding = ConnectorBinding(scope=scope, operation=node.operation, grant_id=node.grant_id,
                                   run_id=scope.root_run_id, call_id="visit_1", input_id=turn)
        receipt = ConnectorEvidence.model_validate({
            "binding": binding, "requester_auth_version": 1, "requester_role": "admin",
            "phase": "dispatch_claimed",
            "dispatch": {"method": "POST", "path": "https://piping.example.test/api/v1/mcp",
                         "payload": {}, "desired": {}, "before": None, "claimed_at": admitted.deadline},
            "acknowledgement": {"group_id": "10000000-0000-4000-8000-000000000001", "status": "queued"},
        })
        async with self.sessions.begin() as db:
            db.add_all([
                Turn(id=turn, session_id=scope.session_id, actor_id=scope.actor_id, request_key=turn,
                     request_fingerprint="f", prompt="fixture", model="test", status="stopped",
                     workflow_id="taskonaut-turn-retired"),
                admitted,
                AgentGraphRun(turn_id=turn, node_id=node.id, visit=1, transitions=0, state="completed"),
                AgentGraphVisit(turn_id=turn, ordinal=1, node_id=node.id, started_at=admitted.deadline),
                AgentGraphAuthority(id=scope.authority_id, root_turn_id=turn, child_key="root", scope_digest="a" * 64,
                                    manifest_digest=admitted.manifest_digest, policy="{}"),
                Effect(id=binding.effect_id(), session_id=scope.session_id, turn_id=turn, actor_id=scope.actor_id,
                       tool_name=scoped_operation_name("piping_playbook", node.grant_id, node.operation),
                       arguments="{}", fingerprint="a" * 64, state="confirmed", resolution=receipt.model_dump_json()),
            ])
        async with self.sessions() as db:
            own = await self.graphs.steps(db, turn, viewer_id=scope.actor_id)
            other = await self.graphs.steps(db, turn, viewer_id="other")
        self.assertIsNone(own.steps[0].output_data)
        self.assertEqual(own.steps[0].effect_id, binding.effect_id())
        self.assertNotIn("effect_id", other.steps[0].model_dump())

    async def test_saved_host_calls_are_listed_without_reading_source_objects(self):
        deterministic = DeterministicNode(id="read", label="Read", operation="gitlab_repository_file",
                                          grant_id="grant", outcomes=("success",))
        wait = WaitNode(id="wait", label="Wait", timeout_seconds=30, reason="Await change",
                        outcomes=("satisfied", "timeout", "unavailable"),
                        wait={"kind": "read_predicate", "operation": "gitlab_repository_file",
                              "grant_id": "grant", "predicate": "result != null",
                              "interval_seconds": 1, "max_attempts": 100})
        manifest = AgentGraphDefinition(
            id="graph", name="Graph", entry_node_id="read", nodes=(deterministic, wait),
            edges=(AgentEdge(id="next", source_node_id="read", on_outcome="success", target_node_id="wait"),
                   *(AgentEdge(id=outcome, source_node_id="wait", on_outcome=outcome, target_node_id=None)
                     for outcome in wait.outcomes)),
        )
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(Turn(id="host", session_id="session", actor_id="actor", request_key="host",
                        request_fingerprint="f", prompt="fixture", model="test", status="completed",
                        workflow_id="taskonaut-turn-host"))
            admission = AgentGraphAdmission(
                turn_id="host", root_turn_id="host", graph_id="graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
            db.add(admission)
            db.add(AgentGraphRun(turn_id="host", node_id="wait", visit=2, transitions=1, state="completed"))
            db.add_all([AgentGraphVisit(turn_id="host", ordinal=1, node_id="read"),
                        AgentGraphVisit(turn_id="host", ordinal=2, node_id="wait"),
                        AgentGraphVisit(turn_id="host", ordinal=3, node_id="read")])
            for call, ordinal in (("host:visit:1", 1), ("host:wait:2:1", 2)):
                # A reservation stores the digest of the dispatched call identity.
                identity = hashlib.sha256(call.encode()).hexdigest()
                db.add(AgentGraphReservation(id=identity, turn_id="host", visit=ordinal,
                                             kind="tool", identity=identity))
            for attempt in range(2, 101):
                identity = hashlib.sha256(f"host:wait:2:{attempt}".encode()).hexdigest()
                db.add(AgentGraphReservation(id=identity, turn_id="host", visit=2, kind="tool", identity=identity))
            binding = self.graphs.pin(admission, wait, 2)
            progress = GraphWaitProgress(wait_id="graph-wait:host:2", mode="read_predicate", node_id="wait",
                                         visit=2, started_at="2026-01-01T00:00:00+00:00",
                                         deadline="2026-01-01T00:01:00+00:00", attempts=1,
                                         state="satisfied", reason="done")
            db.add(Event(session_id="session", turn_id="host", kind="graph_wait", identity=progress.wait_id,
                         content=json.dumps({"binding": {"manifest_digest": binding.manifest_digest,
                             "policy_digest": binding.policy_digest, "node_id": "wait", "visit": 2,
                             "run_id": "host"}, "progress": progress.model_dump(mode="json")})))
        with (patch("taskonaut.source_captures.SourceCaptures.read", new_callable=AsyncMock) as read,
              patch("taskonaut.product_connector_execution.CanonicalConnectorExecution.tool", new_callable=AsyncMock) as tool):
            async with self.sessions() as db:
                listed = await self.graphs.saved_host_calls(db, "host")
            read.assert_not_awaited()
            tool.assert_not_awaited()
        self.assertEqual([call.action_id for call in listed],
                         ["visit_1", *(f"wait_2_{attempt}" for attempt in range(1, 101))])
        self.assertTrue(all(call.name == "gitlab_grant_repository_file" for call in listed))

    async def test_visits_are_paged_with_usage_and_explicit_gaps(self):
        async with self.sessions() as db:
            first = await self.graphs.steps(db, "turn", after=0, limit=1)
            second = await self.graphs.steps(db, "turn", after=1, limit=1)

        self.assertEqual((first.turn_id, first.run_id, len(first.steps), first.next_after),
                         ("turn", "turn", 1, 1))
        step = first.steps[0]
        self.assertEqual((step.ordinal, step.node_id, step.model_reservations, step.tool_reservations,
                          step.inference_requests, step.input_tokens, step.output_tokens, step.cost_usd),
                         (1, "agent", 1, 2, 1, 10, 5, "0.001"))
        self.assertEqual(step.missing, ())
        self.assertEqual((step.cost.state, step.cost.known_usd), ("complete", "0.001"))
        self.assertEqual([(item.phase, item.status, item.cost_usd) for item in step.attempts],
                         [("unrecorded", "completed", "0.001")])
        self.assertEqual((step.attempts_limited, step.retried_attempts, step.delegated),
                         (False, 0, False))
        self.assertEqual(step.updated_at, "2026-01-01T00:00:01+00:00")
        self.assertIn("inference_usage", second.steps[0].missing)
        self.assertIsNone(second.steps[0].cost_usd)
        self.assertEqual((second.steps[0].cost.state, second.steps[0].cost.known_usd),
                         ("unknown", None))
        self.assertEqual(second.steps[0].attempts, ())
        self.assertEqual(second.steps[0].model_reservations, 1)
        self.assertIsNone(second.next_after)
        self.assertIn("typed_node_outputs", second.coverage)
        # Run totals cover every durable visit, so both pages report one row.
        self.assertEqual(first.usage, second.usage)
        self.assertEqual(first.usage.attempts, 1)
        self.assertIn("attempt_phase_not_recorded", first.gaps)

    async def test_run_turns_include_continuations_but_never_another_conversation(self):
        async with self.sessions.begin() as db:
            first = await db.get(Turn, "turn")
            first.created_at = "2026-01-01T00:00:00+00:00"
            original = await db.get(AgentGraphAdmission, "turn")
            for index, (identity, session) in enumerate([("continued", "session"), ("child", "elsewhere")], 1):
                db.add(Turn(
                    id=identity, session_id=session, actor_id="actor", request_key=identity,
                    request_fingerprint="f", prompt="fixture", model="test", status="completed",
                    workflow_id=f"taskonaut-turn-{identity}", created_at=f"2026-01-01T00:0{index}:00+00:00",
                    finished_at=f"2026-01-01T00:0{index}:30+00:00",
                ))
                db.add(AgentGraphAdmission(
                    turn_id=identity, root_turn_id="turn", graph_id="graph", revision=1,
                    revision_digest=original.revision_digest, manifest=original.manifest, routes=original.routes,
                    manifest_digest=original.manifest_digest, deadline=original.deadline,
                ))
        async with self.sessions() as db:
            status = await self.graphs.status(db, "continued")
            self.assertEqual([row.id for row in status.turns], ["turn", "continued"])
            self.assertEqual(status.turns[-1].finished_at, "2026-01-01T00:01:30+00:00")
            self.assertEqual(status.active_visits, ())
            self.assertEqual((await self.graphs.status(db, "turn")).turns, status.turns)
            self.assertEqual([row.id for row in (await self.graphs.status(db, "child")).turns], ["child"])

    async def test_only_admitted_turns_can_link_calls_to_recorded_root_visits(self):
        async with self.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            db.add(AgentGraphAdmission(
                turn_id="continued", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest=admission.revision_digest, manifest=admission.manifest,
                routes=admission.routes, manifest_digest=admission.manifest_digest, deadline=admission.deadline,
            ))
        calls = [
            {"source_turn_id": turn_id, "source_step_ordinal": ordinal}
            for turn_id, ordinal in [("turn", 1), ("continued", 2), ("continued", 3), ("other", 1)]
        ]
        await confirm_tool_provenance(SimpleNamespace(sessions=self.sessions), calls)
        self.assertEqual(
            [(call["source_turn_id"], call["source_step_ordinal"]) for call in calls],
            [("turn", 1), ("turn", 2), (None, None), (None, None)],
        )

    async def test_finished_at_comes_from_the_bound_completion_event(self):
        async with self.sessions.begin() as db:
            db.add(Event(
                session_id="session", turn_id="turn", kind="graph_visit_finished",
                identity="graph_visit_finished:turn:1",
                created_at="2026-01-01T00:00:02+00:00",
                content=json.dumps({
                    "run_id": "turn", "ordinal": 1, "finished_at": "2026-01-01T00:00:02+00:00",
                }),
            ))
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        self.assertEqual(page.steps[0].finished_at, "2026-01-01T00:00:02+00:00")
        self.assertIsNone(page.steps[1].finished_at)

    async def test_unbound_or_unreadable_completion_is_not_an_end(self):
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 2))
            visit.output_digest = "c" * 64
            db.add(Event(
                session_id="session", turn_id="turn", kind="graph_visit_finished",
                identity="graph_visit_finished:turn:1",
                created_at="2026-01-01T00:00:02+00:00",
                content=json.dumps({
                    "run_id": "other", "ordinal": 1, "finished_at": "2026-01-01T00:00:02+00:00",
                }),
            ))
            db.add(Event(
                session_id="session", turn_id="turn", kind="graph_visit_finished",
                identity="graph_visit_finished:turn:2", content="not json",
            ))
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=2)

        first, second = page.steps
        self.assertIsNone(first.finished_at)
        self.assertIsNone(second.finished_at)
        # The only nearby time facts are the visit's own ledger update and the
        # next visit's start; neither becomes a substituted end.
        self.assertEqual(first.updated_at, "2026-01-01T00:00:01+00:00")
        self.assertEqual(second.started_at, "2026-01-01T00:01:00+00:00")

    async def test_missing_catalog_rows_are_not_invented(self):
        async with self.sessions.begin() as db:
            usage = await db.get(InferenceUsage, "usage-1")
            await db.delete(usage)
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=1)
        step = page.steps[0]
        self.assertIn("inference_usage", step.missing)
        self.assertIsNone(step.input_tokens)
        self.assertIsNone(step.cost_usd)
        self.assertEqual(step.model_reservations, 1)

    async def test_settled_output_exposes_outcome_summary_and_artifact_references(self):
        from taskonaut.agent_graph_contracts import NodeResult

        result = NodeResult(outcome="done", summary="Read the file.", artifacts=("a" * 32,),
                            data={"text": "ok"})
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.output = result.model_dump_json().encode()
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=1)

        step = page.steps[0]
        self.assertEqual((step.outcome, step.summary), ("done", "Read the file."))
        self.assertEqual(step.artifacts, ("a" * 32,))
        self.assertEqual(step.output_data, {"text": "ok"})
        self.assertNotIn("node_output", step.missing)

    async def test_unreadable_output_is_reported_not_silently_dropped(self):
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.output = b"not a node result"
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=1)

        step = page.steps[0]
        self.assertIn("node_output", step.missing)
        self.assertIsNone(step.outcome)
        self.assertEqual(step.artifacts, ())

    async def test_agent_selection_and_provider_versions_are_separate_records(self):
        async with self.sessions.begin() as db:
            usage = await db.get(InferenceUsage, "usage-1")
            usage.graph_effort = "high"
            usage.response_model = "test-2026-01-01"
            usage.reasoning_tokens = 7
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=1)

        step = page.steps[0]
        self.assertEqual(step.node_kind, "agent")
        self.assertIsNotNone(step.selection)
        self.assertEqual((step.selection.model, step.selection.effort), ("test", None))
        self.assertEqual(step.recorded_models, ("test",))
        self.assertEqual(step.response_models, ("test-2026-01-01",))
        self.assertEqual(step.reasoning_tokens, 7)
        self.assertIsNone(step.operation)
        self.assertIsNone(step.plan)

    async def test_absent_provider_versions_stay_absent(self):
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=0, limit=1)

        step = page.steps[0]
        self.assertEqual((step.response_models, step.reasoning_tokens), ((), None))

    async def admit_context_node(self) -> str:
        """Admit a dedicated context-bearing root graph and return its turn.

        Admissions are immutable, so the projection needs its own admitted run
        rather than an amended row of the fixture above.
        """
        manifest = AgentGraphDefinition(
            id="context-graph", name="Context graph", entry_node_id="agent",
            nodes=(AgentNode(
                id="agent", label="Agent", selection=ModelSelection(model="test", effort=None),
                outcomes=("done",), context=context_requirements(),
            ),),
            edges=(AgentEdge(id="edge", source_node_id="agent", on_outcome="done", target_node_id=None),),
        )
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(Turn(id="context-turn", session_id="session", actor_id="actor",
                        request_key="context-turn", request_fingerprint="f", prompt="fixture",
                        model="test", status="completed", workflow_id="taskonaut-turn-context-turn"))
            db.add(AgentGraphAdmission(
                turn_id="context-turn", root_turn_id="context-turn", graph_id="context-graph",
                revision=1, revision_digest="e" * 64, manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="context-turn", node_id="agent", visit=2,
                                 transitions=1, state="completed"))
            db.add(AgentGraphVisit(turn_id="context-turn", ordinal=1, node_id="agent",
                                   started_at="2026-01-01T00:00:00+00:00", output_digest="b" * 64,
                                   conversation_ref="conversation-1", next_visit=2))
            db.add(AgentGraphVisit(turn_id="context-turn", ordinal=2, node_id="agent",
                                   started_at="2026-01-01T00:01:00+00:00"))
        return "context-turn"

    @staticmethod
    async def retained_manifests(*seeded):
        """Seed manifest artifacts in creation order and return the reading stub."""
        stored = {}
        for row, content in seeded:
            stored[row.digest] = content

        class Objects:
            async def get(self, digest):
                return stored[digest]

        return Objects()

    async def test_context_manifest_window_is_projected_per_visit(self):
        turn = await self.admit_context_node()
        used = context_manifest("turn", "a")
        re_evaluated = context_manifest("turn", "b")
        resumed = context_manifest("turn", "c")
        seeded = []
        async with self.sessions.begin() as db:
            for content, created_at in ((used, "2025-12-31T23:59:00+00:00"),
                                        (re_evaluated, "2026-01-01T00:00:30+00:00"),
                                        (resumed, "2026-01-01T00:01:30+00:00")):
                raw = content.model_dump_json().encode()
                row = Artifact(id=hashlib.sha256(raw).hexdigest()[:36], session_id="session", turn_id=turn,
                               name=MANIFEST_PREFIX + "fixture", media_type="application/json",
                               digest=hashlib.sha256(raw).hexdigest(), content_hash=hashlib.sha256(raw).hexdigest(),
                               size=len(raw), created_at=created_at)
                db.add(row)
                seeded.append((row, raw))
        objects = await self.retained_manifests(*seeded)
        async with self.sessions() as db:
            page = await self.graphs.steps(db, turn, after=0, limit=2, objects=objects)

        first, second = page.steps
        self.assertNotIn("context_manifest", first.missing)
        self.assertEqual([item.values for item in first.context.used], [("a" * 40,)])
        self.assertEqual([item.values for item in first.context.refreshed], [("b" * 40,)])
        self.assertEqual(first.context.manifest.digest, hashlib.sha256(re_evaluated.model_dump_json().encode()).hexdigest())
        self.assertNotIn("context_manifest", second.missing)
        self.assertEqual([item.values for item in second.context.used], [("b" * 40,)])
        self.assertEqual([item.values for item in second.context.refreshed], [("c" * 40,)])

    async def test_missing_context_manifest_is_reported_not_invented(self):
        turn = await self.admit_context_node()
        async with self.sessions() as db:
            page = await self.graphs.steps(db, turn, after=0, limit=1, objects=manifest_objects([]))

        step = page.steps[0]
        self.assertIsNone(step.context)
        self.assertIn("context_manifest", step.missing)


class PlanProjectionTests(unittest.IsolatedAsyncioTestCase):
    """A retained plan is a receipt only while its fingerprint matches."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(AgentGraphVisit.__table__.create)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.security = SimpleNamespace(
            unseal=lambda value: value.encode() if isinstance(value, str) else value,
        )
        self.graphs = AgentGraphs(SimpleNamespace(security=self.security))
        self.plan = SubworkflowPlan(
            digest="c" * 64, node_id="fan", visit=1, graph=GraphReference(id="child", revision=2),
            dependency_digest="d" * 64, item_key="item", max_concurrency=2, on_error="collect",
            workspace="none", deadline=datetime(2026, 1, 1, tzinfo=UTC),
        )

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_plan_is_projected_with_its_fingerprint(self):
        encoded = self.plan.model_dump_json()
        async with self.sessions() as db:
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=1, node_id="fan", plan=encoded,
                plan_fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
            ))
            await db.commit()
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            projected = self.graphs._step_plan(visit)

        self.assertEqual((projected.receipt, projected.items, projected.max_concurrency),
                         ("c" * 64, 0, 2))
        self.assertEqual((projected.graph.id, projected.graph.revision), ("child", 2))
        self.assertNotIn("inputs", projected.model_dump())

    async def test_a_tampered_plan_is_not_projected(self):
        encoded = self.plan.model_dump_json()
        async with self.sessions() as db:
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=1, node_id="fan", plan=encoded,
                plan_fingerprint="e" * 64,
            ))
            await db.commit()
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            projected = self.graphs._step_plan(visit)

        self.assertIsNone(projected)
