"""Independent decisions bind to one exact reviewed version and never self-approve.

The graph is authored and published, admitted, then driven through the native
DAG frontier. Reviewers record host-retained decisions; the gate evaluates only
decisions matching the recomputed version digest, and a gated handoff reaches
the next step only after the gate approved.
"""

import asyncio
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai import Conversation, ConversationTypeAdapter, ToolDefinition
from pydantic_ai.models.test import TestModel
from sqlalchemy import select

from taskonaut.agent import make_agent
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    EvidenceGateNode,
    EvidenceReworkPolicy,
    GraphArtifactOutput,
    GraphAuthorityPolicy,
    GraphLimits,
    GraphNeed,
    GraphParameter,
    ModelSelection,
    NodeLimits,
    NodeResult,
    persisted_content_digest,
)
from taskonaut.agent_graph_evidence_tools import EVIDENCE_TOOL, EvidenceGateCapability
from taskonaut.agent_graph_instance import LaunchInputs, admitted_parameters, record_inputs
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDefault,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_runtime import permits
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.history_handoff import AgentCheckpoint, load_history_checkpoint, save_history_checkpoint
from taskonaut.inference_routes import InferenceRoute
from taskonaut.maintenance_workspace import maintenance_boundary
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.product_drain import ProductDrainService
from taskonaut.product_drain_models import ProductDrainReceipt, ProductDrainState
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores
from taskonaut.workflow import TurnWorkflow

MODEL = "decision-model"
ALTERNATE = "decision-reviewer-model"
ACTOR = "private-product-principal:".ljust(512, "x")
TURN_LIMITS = GraphLimits(
    visits=32, transitions=32, model_steps=32, inference_requests=32,
    tool_calls=32, deadline_seconds=3600,
)


def agent(node_id, outcomes, *, outputs=(), model=MODEL, instructions=None):
    return AgentNode(
        id=node_id,
        label=node_id.title(),
        selection=ModelSelection(model=model, effort=None),
        instructions=instructions or f"Run the {node_id} visit.",
        outputs=outputs,
        outcomes=outcomes,
        limits=NodeLimits(visits=4, inference_requests=8, deadline_seconds=600),
    )


def evidence_graph(*, required=2, distinct_model=False, criteria=False, rework=None):
    gate = EvidenceGateNode(
        id="gate",
        label="Gate",
        outcomes=("approved", "blocked"),
        subject=("plan",),
        deciders=("review_a", "review_b"),
        required_decisions=required,
        distinct_model=distinct_model,
        inputs={"criteria": {"kind": "input", "key": "prompt"}} if criteria else {},
        outputs=("decisions", "version", "approved", "reasons"),
        rework=rework,
    )
    return AgentGraphDefinition(
        id="decision-graph",
        name="Decision graph",
        entry_node_id="author",
        nodes=(
            agent("author", ("ready",), outputs=("plan",)),
            agent("review_a", ("done",), model=ALTERNATE),
            agent("review_b", ("done",), model=ALTERNATE),
            gate,
            agent("apply", ("done",)),
        ),
        edges=(
            AgentEdge(id="author-a", source_node_id="author", on_outcome="ready", target_node_id="review_a"),
            AgentEdge(id="author-b", source_node_id="author", on_outcome="ready", target_node_id="review_b"),
            AgentEdge(id="a-gate", source_node_id="review_a", on_outcome="done", target_node_id="gate"),
            AgentEdge(id="b-gate", source_node_id="review_b", on_outcome="done", target_node_id="gate"),
            AgentEdge(id="gate-apply", source_node_id="gate", on_outcome="approved", target_node_id="apply"),
            AgentEdge(id="gate-end", source_node_id="gate", on_outcome="blocked", target_node_id=None),
            AgentEdge(id="apply-end", source_node_id="apply", on_outcome="done", target_node_id=None),
        ),
        artifact_outputs=(
            GraphArtifactOutput(id="plan", node_id="author", name="plan.txt", type="text"),
        ),
        needs=(
            GraphNeed(node_id="review_a", source_node_id="author", artifact_ids=("plan",)),
            GraphNeed(node_id="review_b", source_node_id="author", artifact_ids=("plan",)),
            GraphNeed(node_id="gate", source_node_id="review_a", artifact_ids=()),
            GraphNeed(node_id="gate", source_node_id="review_b", artifact_ids=()),
            GraphNeed(node_id="apply", source_node_id="gate", artifact_ids=()),
            GraphNeed(node_id="apply", source_node_id="author", artifact_ids=("plan",)),
        ),
        limits=TURN_LIMITS,
    )


def terminal_delivery_graph():
    graph = evidence_graph()
    value = graph.model_dump(mode="json")
    value["nodes"] = [node for node in value["nodes"] if node["id"] != "apply"]
    gate = next(node for node in value["nodes"] if node["id"] == "gate")
    gate["delivery"] = {
        "artifact_id": "plan", "process_id": "delivery-process", "process_revision": 1,
        "grant_id": "gitlab-grant", "project_id": "123", "target_ref": "main",
        "deadline": "2099-01-01T00:00:00Z",
        "external_decision": {"approvers": [{"user_id": 1, "username": "reviewer"}]},
    }
    value["edges"] = [edge for edge in value["edges"] if edge["id"] != "apply-end"]
    next(edge for edge in value["edges"] if edge["id"] == "gate-apply")["target_node_id"] = None
    value["needs"] = [need for need in value["needs"] if need["node_id"] != "apply"]
    return value


def routed_evidence_graph(*, rework=None):
    graph = evidence_graph(rework=rework)
    route = ConditionNode(
        id="route", label="Task type", predicate="task_kind == 'bug'",
        inputs={"task_kind": {"kind": "input", "key": "task_kind"}},
        outcomes=("true", "false", "missing", "error"),
    )
    return AgentGraphDefinition(
        id=graph.id, name=graph.name, entry_node_id=route.id,
        parameters=(GraphParameter(
            key="task_kind", label="Task type", type="string", required=True, choices=("bug", "feature"),
        ),),
        nodes=(route, *graph.nodes, agent("feature_plan", ("done",))),
        edges=(*graph.edges, *(
            AgentEdge(id=identity, source_node_id=source, on_outcome=outcome, target_node_id=target)
            for identity, source, outcome, target in (
                ("route-bug", route.id, "true", "author"),
                ("route-feature", route.id, "false", "feature_plan"),
                ("route-missing", route.id, "missing", None),
                ("route-error", route.id, "error", None),
                ("feature-end", "feature_plan", "done", None),
            )
        )),
        artifact_outputs=graph.artifact_outputs, needs=graph.needs, limits=graph.limits,
    )


def parallel_rework_graph(*, overlap=False):
    original = evidence_graph(rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2))
    payload = original.model_dump(mode="json")
    for node in payload["nodes"]:
        node["id"] = "other_" + node["id"]
        if node["kind"] == "evidence_gate":
            node["subject"] = ["other_plan"]
            node["deciders"] = ["other_" + item for item in node["deciders"]]
            node["rework"]["from_nodes"] = ["other_author"]
        if node["id"] == "other_author":
            node["outputs"] = ["other_plan"]
    for edge in payload["edges"]:
        edge["id"] = "other_" + edge["id"]
        edge["source_node_id"] = "other_" + edge["source_node_id"]
        if edge["target_node_id"] is not None:
            edge["target_node_id"] = "other_" + edge["target_node_id"]
    payload["entry_node_id"] = "other_author"
    payload["artifact_outputs"][0].update(id="other_plan", node_id="other_author")
    for need in payload["needs"]:
        need["node_id"] = "other_" + need["node_id"]
        need["source_node_id"] = "other_" + need["source_node_id"]
        need["artifact_ids"] = ["other_plan"] if need["artifact_ids"] else []
    other = AgentGraphDefinition.model_validate(payload)
    shared = tuple(
        GraphNeed(node_id=review, source_node_id="author")
        for review in other.node("other_gate").deciders
    ) if overlap else ()
    entry = ConditionNode(
        id="start", label="Start", predicate="True", outcomes=("true", "false", "missing", "error"),
    )
    return AgentGraphDefinition(
        id=original.id, name=original.name, entry_node_id=entry.id,
        nodes=(entry, *original.nodes, *other.nodes),
        edges=(*original.edges, *other.edges, *(
            AgentEdge(id=identity, source_node_id=entry.id, on_outcome=outcome, target_node_id=target)
            for identity, outcome, target in (
                ("start-first", "true", "author"), ("start-other", "true", "other_author"),
                ("start-false", "false", None), ("start-missing", "missing", None), ("start-error", "error", None),
            )
        )),
        artifact_outputs=(*original.artifact_outputs, *other.artifact_outputs),
        needs=(*original.needs, *other.needs, *shared), limits=original.limits,
    )


class EvidenceGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_return_from_rejected_delivery_starts_one_private_api_entry(self):
        await self.check_delivery_return(deterministic_entry=False)

    async def test_delivery_return_does_not_apply_the_product_run_connection_check(self):
        await self.check_delivery_return(deterministic_entry=True)

    async def check_delivery_return(self, *, deterministic_entry: bool):
        from fastapi import HTTPException

        from taskonaut.acceptance_service import AcceptanceSummary
        from taskonaut.agent_graph_delivery_return import DeliveryReturnRequest, start_return
        from taskonaut.agent_graph_evidence import subject_version
        from taskonaut.agent_graph_models import AgentGraphDraft
        from taskonaut.goal_models import Goal

        value = terminal_delivery_graph()
        gate_value = next(node for node in value["nodes"] if node["id"] == "gate")
        gate_value["delivery"]["deadline"] = "2001-01-02T00:00:00Z"
        gate_value["rework"] = {
            "from_nodes": ["author"], "max_attempts": 2,
            "return_process": {"id": "delivery-return", "revision": 1},
        }
        source = AgentGraphDefinition.model_validate(value)
        returning = routed_evidence_graph().model_dump(mode="json")
        route = next(node for node in returning["nodes"] if node["id"] == "route")
        route["predicate"] = "step == 'author'"
        route["inputs"] = {"step": {"kind": "input", "key": "return_to"}}
        api_entry = "route"
        if deterministic_entry:
            api_entry = "return_project"
            returning["nodes"].append({
                "id": api_entry, "label": "Read project", "kind": "deterministic",
                "operation": "gitlab_project", "grant_id": "gitlab-grant",
                "inputs": {"project_id": {"kind": "literal", "value": 123}},
                "outcomes": ["success"],
            })
            returning["edges"].append({
                "id": "return-project-route", "source_node_id": api_entry,
                "on_outcome": "success", "target_node_id": "route",
            })
        returning.update(
            id="delivery-return", internal=True, entry_node_id="feature_plan",
            entries=[{"id": "return-review", "kind": "api", "target_node_id": api_entry}],
            parameters=[{"key": "return_to", "label": "Return step", "type": "string",
                         "required": True, "choices": ["author"]}],
        )
        return_graph = AgentGraphDefinition.model_validate(returning)
        head, submission_id = "a" * 40, "b" * 64
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, ACTOR)
            foreign = User(id="foreign", username="foreign", display_name="Foreign", password="unused",
                           role="member", enabled=True, auth_version=1)
            db.add(foreign)
            draft = await self.graphs.save(return_graph, 0, actor, transaction=db)
            await self.graphs.publish(return_graph.id, draft.version, actor, transaction=db)
            db.add(Session(id="delivery", owner_id=ACTOR, visibility="private", model=MODEL))
            await db.flush()
            for turn_id, session_id, prompt in (
                ("run", "session", "The original specification."),
                ("delivery-turn", "delivery", "The rejected content is not a new input."),
            ):
                db.add(Turn(
                    id=turn_id, session_id=session_id, actor_id=ACTOR, model=MODEL,
                    status="completed", request_key=turn_id, request_fingerprint=turn_id,
                    prompt=self.security.seal(prompt), workflow_id=f"workflow-{turn_id}", connections="[]",
                    result_accepted=True,
                ))
            await db.flush()
            routes = self.graphs.route_pins(source)
            admission = AgentGraphAdmission(
                turn_id="run", root_turn_id="run", graph_id=source.id, revision=1,
                revision_digest="c" * 64, manifest=source.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(source, routes), deadline="2001-01-01T00:00:00+00:00",
            )
            db.add(admission)
            await db.flush()
            db.add(AgentGraphRun(turn_id="run", node_id="gate", visit=4, state="completed"))
            await db.flush()
            author = NodeResult(outcome="ready", summary="Plan", data={"plan": "Rejected delivery's original plan"})
            raw = author.model_dump_json()
            db.add(AgentGraphVisit(
                turn_id="run", ordinal=1, node_id="author", output=self.security.seal(raw),
                output_digest=persisted_content_digest(raw),
            ))
            await db.flush()
            gate = source.node("gate")
            scope = RunScope("session", "run", ACTOR, MODEL, graph=self.graphs.pin(admission, gate, 4))
            version = await subject_version(db, self.database, scope, source, gate)
            raw = NodeResult(outcome="approved", summary="Approved", data={"version": version.digest}).model_dump_json()
            db.add(AgentGraphVisit(
                turn_id="run", ordinal=4, node_id="gate", output=self.security.seal(raw),
                output_digest=persisted_content_digest(raw),
            ))
            summary = AcceptanceSummary.model_validate({
                "submission_id": submission_id, "decision_id": "d" * 64, "pending": False, "outcome": "blocked",
                "advisories": [], "receipt_references": [],
                "gaps": [{"code": "external_decision_changes_requested", "category": "evidence_failed",
                          "next_action": "Return after review."}],
                "candidate": {"session_id": "delivery", "generation": 1, "phase": "source", "subject": {
                    "kind": "delivery", "grant_id": "gitlab-grant", "origin": "https://git.example.test",
                    "project_id": "123", "iid": 4, "mr_id": 25, "source_branch": "taskonaut/example",
                    "target_branch": "main", "sha": head, "pipeline_id": 72,
                    "pipeline_source": "merge_request_event", "target_protected": True,
                }},
            })
            db.add(Goal(
                session_id="delivery", owner_id=ACTOR, auth_version=actor.auth_version, source_turn_id="run",
                objective=self.security.seal("Deliver"), model=MODEL, grants_key="0" * 64,
                status="blocked", acceptance_summary=self.security.seal(summary.model_dump_json()),
            ))
            provenance = {"root_turn_id": "run", "child_session_id": "delivery", "child_turn_id": "delivery-turn"}
            proof = {"root_turn_id": "run", "gate_id": "gate", "version": version.digest,
                     "artifact_id": "plan", "artifact_digest": version.artifact_digests["plan"]}
            pin = {
                "root_turn_id": "run", "session_id": "session", "actor_id": ACTOR,
                "actor_auth_version": actor.auth_version, "graph_id": admission.graph_id,
                "graph_revision": admission.revision, "graph_revision_digest": admission.revision_digest,
                "manifest_digest": admission.manifest_digest, "root_deadline": admission.deadline,
                "choices": [{"gate_id": "gate", "delivery": gate.delivery.model_dump(mode="json"),
                             "grant_revision": 1, "process_digest": "0" * 64}],
            }
            for event_id, kind, contents, session_id, turn_id in (
                ("graph-terminal-delivery-pin:run", "graph_terminal_delivery_pin", pin, "session", "run"),
                ("graph-terminal-delivery-child:delivery-turn", "graph_terminal_delivery_child",
                 provenance, "delivery", "delivery-turn"),
                ("graph-terminal-delivery:run", "graph_terminal_delivery",
                 {**provenance, "proof": proof}, "session", "run"),
            ):
                db.add(Event(
                    session_id=session_id, turn_id=turn_id, identity=event_id, kind=kind,
                    content=self.security.seal(json.dumps(contents)),
                ))
        request = DeliveryReturnRequest(submission_id=submission_id, head=head, step="author", reason="Verify the edge case.")
        final_submission = SimpleNamespace(turn_id="delivery-turn")
        with (
            patch.object(self.database.acceptance, "load", return_value=(final_submission, summary)),
            patch.object(self.database.acceptance, "final", return_value=summary),
        ):
            async with self.database.sessions.begin() as db:
                with self.assertRaises(PermissionError):
                    await self.graphs.lock_terminal_delivery_pin(db, "run")
            async with self.database.sessions.begin() as db:
                draft = await db.get(AgentGraphDraft, return_graph.id)
                draft.definition = return_graph.model_copy(update={"retired": True}).model_dump_json()
            with self.assertRaises(HTTPException):
                await start_return(self.database, actor, "delivery", request)
            async with self.database.sessions.begin() as db:
                draft = await db.get(AgentGraphDraft, return_graph.id)
                draft.definition = return_graph.model_dump_json()
            result = await start_return(self.database, actor, "delivery", request)
            self.assertEqual(await start_return(self.database, actor, "delivery", request), result)
            with self.assertRaises(HTTPException) as denied:
                await start_return(self.database, foreign, "delivery", request)
            self.assertIn(denied.exception.status_code, (403, 404))
            for change in ({"head": "e" * 40}, {"step": "feature_plan"}, {"reason": "Another version."}):
                with self.subTest(change=change), self.assertRaises(HTTPException) as error:
                    await start_return(self.database, actor, "delivery", request.model_copy(update=change))
                self.assertEqual(error.exception.status_code, 409)
            async with self.database.sessions.begin() as db:
                await self.database.goals.lock(db, actor, "delivery")
                (await db.get(Goal, "delivery")).status = "cleared"
            with self.assertRaises(HTTPException) as cleared:
                await start_return(self.database, actor, "delivery", request)
            self.assertEqual(cleared.exception.status_code, 409)
        async with self.database.sessions() as db:
            turn = await db.get(Turn, result.turn_id)
            session = await db.get(Session, result.session_id)
            self.assertEqual((session.owner_id, session.visibility, turn.status), (ACTOR, "private", "queued"))
            self.assertEqual(turn.connections, "[]")
            body = self.security.unseal(turn.prompt).decode()
            self.assertIn("The original specification.", body)
            self.assertIn("Verify the edge case.", body)
            self.assertNotIn("Rejected delivery's original plan", body)
            first = await db.get(AgentGraphVisit, (turn.id, 1))
            self.assertEqual(first.node_id, api_entry)
            params = await admitted_parameters(self.database, db, turn.id)
            self.assertEqual(params, {"return_to": "author"})
        if deterministic_entry:
            return
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, result.turn_id)
        await self.database.prepare(claimed.id)
        route = await self.prepare(1, claimed.id)
        decision = await self.graphs.execute_condition(route.scope, claimed.id)
        self.assertEqual(decision.outcome, "true")
        await self.settle_result(route.scope, decision)
        [ordinal] = (await self.graphs.frontier(claimed.id, self.objects)).ready_visits
        self.assertEqual((await self.prepare(ordinal, claimed.id)).scope.graph.node_id, "author")

    async def test_return_carries_only_approved_data_from_settled_needs(self):
        from taskonaut.agent_graph_delivery_return import unchanged_upstream, verify_return_step
        from taskonaut.agent_graph_evidence import subject_version

        value = parallel_rework_graph().model_dump(mode="json")
        next(edge for edge in value["edges"] if edge["id"] == "other_gate-end")["target_node_id"] = "apply"
        value["edges"].append({
            "id": "optional-approved-route", "source_node_id": "other_gate",
            "on_outcome": "approved", "target_node_id": "apply",
        })
        source = AgentGraphDefinition.model_validate(value)
        await self.admitted(source)
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "run")
            admission = await db.get(AgentGraphAdmission, root.id)

            def settle(row, outcome, data=None):
                raw = NodeResult(outcome=outcome, summary="Settled for return", data=data or {}).model_dump_json()
                row.output = self.security.seal(raw)
                row.output_digest = persisted_content_digest(raw)

            settle(await db.get(AgentGraphVisit, (root.id, 1)), "true")
            for ordinal, (node, outcome, data) in enumerate((
                ("other_author", "ready", {"other_plan": "Unrelated plan"}),
                ("author", "ready", {"plan": "Upstream plan"}),
                ("other_review_a", "done", None), ("other_review_b", "done", None),
                ("review_a", "done", None), ("review_b", "done", None),
            ), start=2):
                visit = AgentGraphVisit(turn_id=root.id, ordinal=ordinal, node_id=node)
                settle(visit, outcome, data)
                db.add(visit)
            await db.flush()
            side = AgentGraphVisit(turn_id=root.id, ordinal=8, node_id="other_gate")
            db.add(side)
            for ordinal, name in ((9, "gate"), (8, "other_gate")):
                gate = source.node(name)
                scope = RunScope("session", root.id, ACTOR, MODEL, graph=self.graphs.pin(admission, gate, ordinal))
                version = await subject_version(db, self.database, scope, source, gate)
                if name == "gate":
                    visit = AgentGraphVisit(turn_id=root.id, ordinal=ordinal, node_id=name)
                    settle(visit, "approved", {"version": version.digest})
                    apply = AgentGraphVisit(turn_id=root.id, ordinal=10, node_id="apply")
                    settle(apply, "done")
                    db.add_all((visit, apply))
                    await db.flush()
                else:
                    settle(side, "approved", {"version": version.digest})
            await db.flush()
            self.assertEqual(json.loads(await unchanged_upstream(db, self.database, root, "apply")), {
                "plan": "Upstream plan",
            })
            settle(side, "blocked")
            await db.flush()
            self.assertEqual(json.loads(await unchanged_upstream(db, self.database, root, "apply")), {
                "plan": "Upstream plan",
            })
            root.request_key = "graph-delivery-return:previous"
            db.add(Turn(id="previous", session_id=root.session_id, actor_id=ACTOR, model=MODEL,
                        status="completed", request_key="previous", request_fingerprint="previous",
                        prompt=self.security.seal("Original request"), workflow_id="workflow-previous"))
            await db.flush()
            db.add(Event(
                session_id=root.session_id, turn_id="previous", identity=root.request_key, kind="graph_delivery_return",
                content=self.security.seal(json.dumps({
                    "request": {"step": "author", "reason": "Recheck plan", "head": "a" * 40, "submission_id": "b" * 64},
                    "result": {"session_id": root.session_id, "turn_id": root.id},
                })),
            ))
            await db.flush()
            await verify_return_step(db, self.database, root, source, source.node("gate"))
            with self.assertRaisesRegex(PermissionError, "skipped"):
                await verify_return_step(db, self.database, root, source, source.node("other_gate"))

    async def test_terminal_delivery_pin_is_sealed_exact_and_idempotent(self):
        from taskonaut.contracts import ExecutionContext, Grant

        graph = AgentGraphDefinition.model_validate(terminal_delivery_graph())
        serial = evidence_graph().model_dump(mode="json")
        serial["nodes"][0]["tools"] = [
            {"kind": "connector", "operation": operation, "grant_id": "gitlab-grant", "required": True}
            for operation in ("gitlab_create_commit", "gitlab_create_merge_request")
        ] + [{"kind": "builtin", "name": "submit_acceptance_candidate", "required": True}]
        serial.update({
            "id": "delivery-process", "name": "Delivery", "entry_node_id": "author",
            "nodes": [serial["nodes"][0]],
            "edges": [{"id": "end", "source_node_id": "author", "on_outcome": "ready", "target_node_id": None}],
            "artifact_outputs": [], "needs": [],
        })
        target = AgentGraphDefinition.model_validate(serial)
        grant = Grant("gitlab-grant", "gitlab", 7, "", False, {
            "product": {"account_scope": "full", "base_url": "https://git.example.test"},
        })
        async def resolve(_db, _actor, ids, **_kwargs):
            return [grant] if ids == [grant.id] else []

        grant_patch = patch.object(self.database, "resolve_grants", side_effect=resolve)
        grant_patch.start()
        self.addCleanup(grant_patch.stop)
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, ACTOR)
            draft = await self.graphs.save(target, 0, actor, transaction=db)
            publication = await self.graphs.publish(target.id, draft.version, actor, transaction=db)
            await self.graphs.save(graph, 0, actor, transaction=db)
            turn = Turn(
                id="run", session_id="session", actor_id=ACTOR, model=MODEL,
                status="running",
                request_key="run", request_fingerprint="run", prompt=self.security.seal("Plan task"),
                workflow_id="workflow-run", connections="[]",
            )
            db.add(turn)
            await db.flush()
            (await db.get(Session, "session")).active_turn = turn.id
            routes = self.graphs.route_pins(graph)
            db.add(AgentGraphAdmission(
                turn_id=turn.id, root_turn_id=turn.id, graph_id=graph.id, revision=2,
                revision_digest="a" * 64, manifest=graph.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(graph, routes), deadline="2099-01-02T00:00:00+00:00",
            ))
            await db.flush()
            context = ExecutionContext("private", "web")
            for _ in range(2):
                await self.graphs.pin_terminal_delivery(
                    db, turn, graph, grants=[], context=context, web_launch=True,
                )
                await db.flush()
            event = await db.scalar(select(Event).where(Event.identity == "graph-terminal-delivery-pin:run"))
            pin = json.loads(self.security.unseal(event.content))
            self.assertEqual(pin["actor_id"], ACTOR)
            self.assertEqual(pin["choices"][0]["grant_revision"], 7)
            self.assertEqual(pin["choices"][0]["process_digest"], publication.digest)
            self.assertNotIn("gitlab-grant", event.content)
            with patch.object(self.database, "resolve_grants", return_value=[replace(grant, revision=8)]), \
                    self.assertRaises(PermissionError):
                await self.graphs.pin_terminal_delivery(db, turn, graph, grants=[], context=context, web_launch=True)
            with patch.object(self.database, "resolve_grants", return_value=[]), self.assertRaises(PermissionError):
                await self.graphs.pin_terminal_delivery(db, turn, graph, grants=[], context=context, web_launch=True)
            with self.assertRaises(PermissionError):
                await self.graphs.pin_terminal_delivery(
                    db, turn, graph, grants=[], context=context, web_launch=False,
                )
            turn.connections = json.dumps([grant.id])
            with self.assertRaisesRegex(PermissionError, "must not enter the preparation graph"):
                await self.graphs.pin_terminal_delivery(db, turn, graph, grants=[grant], context=context, web_launch=True)
            turn.connections = "[]"
            db.add(AgentGraphRun(turn_id=turn.id, node_id="gate", visit=4, state="completed"))
            await db.flush()
            with patch.object(self.database, "resolve_grants", side_effect=resolve):
                _, _, checked = await self.graphs.lock_terminal_delivery_pin(db, turn.id)
                self.assertEqual(checked, pin)
                actor.auth_version += 1
                await db.flush()
                with self.assertRaises(PermissionError):
                    await self.graphs.lock_terminal_delivery_pin(db, turn.id)
                actor.auth_version -= 1
                await db.flush()
            async def changed(_db, _actor, ids, **_kwargs):
                return [replace(grant, revision=8)] if ids == [grant.id] else []

            with patch.object(self.database, "resolve_grants", side_effect=changed), \
                    self.assertRaises(PermissionError):
                await self.graphs.lock_terminal_delivery_pin(db, turn.id)

            expires = graph.node("gate").delivery.deadline
            current = expires - timedelta(seconds=1)

            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return current

            async def resolves_at_deadline(_db, _actor, ids, **_kwargs):
                nonlocal current
                if ids == [grant.id]:
                    current = expires
                    return [grant]
                return []

            with (
                patch("taskonaut.agent_graph_service.datetime", Clock),
                patch.object(self.database, "resolve_grants", side_effect=resolves_at_deadline),
                self.assertRaisesRegex(PermissionError, "authority expired"),
            ):
                await self.graphs.lock_terminal_delivery_pin(db, turn.id)
            from taskonaut.agent_graph_evidence import subject_version

            admission = await db.get(AgentGraphAdmission, "run")
            gate = graph.node("gate")
            scope = RunScope("session", "run", ACTOR, MODEL, graph=self.graphs.pin(admission, gate, 4))
            plan = "Approved implementation plan"
            author = NodeResult(outcome="ready", summary="Plan", data={"plan": plan})
            raw_author = author.model_dump_json()
            db.add(AgentGraphVisit(
                turn_id="run", ordinal=1, node_id="author", output=self.security.seal(raw_author),
                output_digest=persisted_content_digest(raw_author),
            ))
            await db.flush()
            subject = await subject_version(db, self.database, scope, graph, gate)
            approved = NodeResult(outcome="approved", summary="Approved", data={"version": subject.digest})
            raw_gate = approved.model_dump_json()
            db.add(AgentGraphVisit(
                turn_id="run", ordinal=4, node_id="gate", output=self.security.seal(raw_gate),
                output_digest=persisted_content_digest(raw_gate),
            ))
            turn.status, turn.result_accepted = "saving", True
            (await db.get(Session, "session")).status = "saving"
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "run")).result_accepted = False
        with patch.object(self.database, "resolve_grants", side_effect=resolve), self.assertRaises(PermissionError):
            await self.graphs.allocate_terminal_delivery("run")
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "run")).result_accepted = True
        with patch.object(self.database, "resolve_grants", side_effect=resolve):
            first = await self.graphs.allocate_terminal_delivery("run")
            second = await self.graphs.allocate_terminal_delivery("run")
            from taskonaut.agent_graph_runtime import terminal_delivery

            with patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=self.database)):
                self.assertEqual(await terminal_delivery("run"), first)
        self.assertEqual(first, second)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, first)).request_key = "renamed-request"
        with patch.object(self.database, "resolve_grants", side_effect=changed), \
                self.assertRaises(PermissionError):
            await self.graphs.allocate_terminal_delivery("run")
        async with self.database.sessions() as db:
            from taskonaut.goal_models import Goal

            child = await db.get(Turn, first)
            goal = await db.get(Goal, child.session_id)
            self.assertEqual(child.status, "queued")
            self.assertEqual(self.database.goals.contract(goal).terms.allowed_effects, ("read", "write", "publish"))
            self.assertEqual(self.database.goals.contract(goal).terms.acceptance_policy.structured_review.kind,
                             "technical_product")
            self.assertEqual(self.security.unseal(child.prompt).decode(), "Approved implementation plan")
            child_scope = RunScope(child.session_id, child.id, ACTOR, child.model, grants=[grant])
            child_scope.goal_contract = self.database.goals.contract(goal)
            with self.assertRaises(PermissionError):
                self.database.goals.authorize_tool(
                    child_scope, "gitlab_merge_merge_request", {}, [grant], grant_id=grant.id,
                )
        from taskonaut.product_connector_execution import CanonicalConnectorExecution

        # Exercise the provider entrypoint without relying on the goal allowance:
        # neither a changed allowance nor a second invocation can dispatch a write.
        require_grant = Mock(side_effect=PermissionError("fixture barrier"))
        executor = CanonicalConnectorExecution(SimpleNamespace(database=self.database, require_grant=require_grant))
        child_scope.goal_generation = goal.generation
        commit = {
            "project_id": "123", "start_sha": "a" * 40, "commit_message": "Implement plan",
            "actions": [{"action": "create", "file_path": "plan.txt", "content": "done"}],
        }
        mr = {"project_id": "123", "source_branch": "taskonaut/fresh",
              "target_branch": "main", "title": "Deliver plan"}
        with patch.object(self.database, "resolve_grants", side_effect=resolve):
            self.assertEqual(
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_project", {"project_id": "123"}),
                (None, None),
            )
            for name, request in (
                ("gitlab_project", {"project_id": "999"}),
                ("gitlab_api_read", {"path": "/projects/123"}),
            ):
                with self.assertRaises(PermissionError):
                    await executor.terminal_delivery_fence(child_scope, grant, name, request)
            fence, _ = await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_commit", commit)
            dispatch_effect = SimpleNamespace(once_fence=None)
            with self.assertRaisesRegex(PermissionError, "fixture barrier"):
                await executor._authorize(child_scope, grant, "gitlab_create_commit", commit, child.id, None, dispatch_effect)
            self.assertEqual(dispatch_effect.once_fence, fence)
            with self.assertRaises(PermissionError):
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_commit", {**commit, "project_id": "999"})
            with self.assertRaises(PermissionError):
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", mr)
            reservation = await self.database.target_claims.reserve_once(
                child_scope, target=fence[0], effect=fence[1], intent=fence[2], digest=fence[3],
            )
            duplicate = await self.database.target_claims.reserve_once(
                child_scope, target=fence[0], effect=fence[1], intent=fence[2], digest=fence[3],
            )
            self.assertEqual((reservation.status, duplicate.status), ("reserved", "already_reserved"))
            with self.assertRaises(PermissionError):
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", mr)
            from taskonaut.connector_effects import ConnectorBinding, ConnectorEvidence
            from taskonaut.models import Effect, now

            ack = {"id": "b" * 40, "branch": "taskonaut/fresh", "start_sha": "a" * 40, "project_id": "123"}
            binding = ConnectorBinding(
                scope=child_scope, operation="gitlab_create_commit", grant_id=grant.id,
                run_id="run-id", call_id="call-id", input_id=child.id,
            )
            evidence = ConnectorEvidence.model_validate({
                "binding": binding, "requester_auth_version": 1, "requester_role": "admin",
                "phase": "dispatch_claimed", "acknowledgement": ack, "readbacks": [ack],
                "observations": [{"outcome": "confirmed", "basis": "current_state", "observed_at": now()}],
                "dispatch": {"method": "POST", "path": "/projects/123/repository/commits",
                             "payload": {"branch": "taskonaut/fresh", "start_sha": "a" * 40, "force": False,
                                         "commit_message": commit["commit_message"], "actions": commit["actions"]},
                             "params": None, "before": None,
                             "desired": {"project_id": "123", "branch": "taskonaut/fresh", "start_sha": "a" * 40},
                             "claimed_at": now()},
            })
            async with self.database.sessions.begin() as db:
                db.add(Effect(
                    id="commit-effect", session_id=child.session_id, turn_id=child.id, actor_id=ACTOR,
                    tool_name="gitlab_create_commit", arguments=self.security.seal(json.dumps(commit)),
                    fingerprint=hashlib.sha256(
                        f"gitlab_create_commit:{json.dumps(commit, sort_keys=True, default=str)}".encode()
                    ).hexdigest(),
                    state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                ))
            mr_fence, observed = await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", mr)
            self.assertEqual(observed, ack)
            self.assertEqual(mr_fence[1], "publish")
            from pydantic_ai.exceptions import ToolFailed

            from taskonaut.connector_effects import ConnectorEffect

            async def retained_mr(identity):
                binding = ConnectorBinding(
                    scope=child_scope, operation="gitlab_create_merge_request", grant_id=grant.id,
                    run_id="run-id", call_id=identity, input_id=child.id,
                )
                reserved = ConnectorEvidence(binding=binding, requester_auth_version=1, requester_role="admin")
                async with self.database.sessions.begin() as db:
                    db.add(Effect(
                        id=identity, session_id=child.session_id, turn_id=child.id, actor_id=ACTOR,
                        tool_name="gitlab_create_merge_request", arguments=self.security.seal(json.dumps(mr)),
                        fingerprint=hashlib.sha256(
                            f"gitlab_create_merge_request:{json.dumps(mr, sort_keys=True, default=str)}".encode()
                        ).hexdigest(),
                        state="pending", resolution=self.security.seal(reserved.model_dump_json()),
                    ))
                effect = ConnectorEffect(
                    self.database, identity, binding, "gitlab_create_merge_request", mr, AsyncMock(),
                )
                effect.once_fence = mr_fence
                await effect.prepare(None, {
                    "source_branch": mr["source_branch"], "target_branch": mr["target_branch"],
                    "source_sha": ack["id"],
                })
                return effect

            first_effect = await retained_mr("mr-effect-one")
            await first_effect._claim("POST", "/projects/123/merge_requests", mr)
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, "mr-effect-one")).state = "failed"
            second_effect = await retained_mr("mr-effect-two")
            with self.assertRaises(ToolFailed):
                await second_effect._claim("POST", "/projects/123/merge_requests", mr)
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, "mr-effect-two")).state = "failed"
            mr_ack = {"id": 1000, "iid": 11, "project_id": 123}
            await first_effect.acknowledge(mr_ack)
            await first_effect.observe("confirmed", "acknowledged_identity", {
                **mr_ack, "source_branch": mr["source_branch"], "target_branch": mr["target_branch"],
                "source_sha": ack["id"],
            })
            candidate = await executor.terminal_delivery_candidate(child_scope, grant, 11, ack["id"])
            self.assertEqual((candidate["mr_id"], candidate["project_id"]), (1000, "123"))
            for bad_iid, bad_sha in ((12, ack["id"]), (11, "c" * 40)):
                with self.assertRaises(PermissionError):
                    await executor.terminal_delivery_candidate(child_scope, grant, bad_iid, bad_sha)
            with patch.object(self.database, "product_connections", SimpleNamespace(execution=executor)), \
                    patch.object(self.database, "authorize_scope", new_callable=AsyncMock), \
                    self.assertRaises(PermissionError):
                await self.database.acceptance.submit(
                    child_scope, run_id=child_scope.root_run_id, call_id="candidate",
                    input_id=child.id, sha=ack["id"], report="done", evidence=(), merge_request_iid=12,
                )
            facts = {**candidate, "mr_id": 9999, "state": "opened", "pipeline_id": 1}
            with patch.object(self.database, "product_connections", SimpleNamespace(execution=executor)), \
                    patch.object(self.database, "authorize_scope", new_callable=AsyncMock), \
                    patch.object(self.database.acceptance, "_delivery_facts", new_callable=AsyncMock, return_value=facts), \
                    self.assertRaises(PermissionError):
                await self.database.acceptance.submit(
                    child_scope, run_id=child_scope.root_run_id, call_id="candidate",
                    input_id=child.id, sha=ack["id"], report="done", evidence=(), merge_request_iid=11,
                )
            for wrong in ({**mr, "source_branch": "foreign"}, {**mr, "target_branch": "other"},
                          {**mr, "project_id": "999"}):
                with self.assertRaises(PermissionError):
                    await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", wrong)
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, "commit-effect")
                row.state = "pending"
            with self.assertRaises(PermissionError):
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", mr)
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, "commit-effect")).state = "confirmed"
                (await db.get(User, ACTOR)).enabled = False
            with self.assertRaises(PermissionError):
                await executor.terminal_delivery_fence(child_scope, grant, "gitlab_create_merge_request", mr)
            async with self.database.sessions.begin() as db:
                (await db.get(User, ACTOR)).enabled = True
        child_scope.goal_contract = None
        for operation, args in (
            ("gitlab_create_commit", {"project_id": "999"}),
            ("gitlab_create_commit", {"project_id": "123"}),
            ("gitlab_create_commit", {"project_id": "123"}),
            ("gitlab_create_merge_request", {"project_id": "123", "source_branch": "foreign"}),
        ):
            with self.subTest(operation=operation, args=args), self.assertRaises(PermissionError):
                await executor._authorize(child_scope, grant, operation, args, child.id, None, None)
        require_grant.assert_called_once_with(child_scope, grant)

    async def test_terminal_delivery_authoring_and_admission_fail_closed(self):
        from pydantic import ValidationError

        from taskonaut.agent_graph_models import AgentGraphDraft, AgentGraphPublication

        value = terminal_delivery_graph()
        graph = AgentGraphDefinition.model_validate(value)
        target = evidence_graph().model_dump_json()
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDraft(id="delivery-process", version=1, definition=target))
            db.add(AgentGraphPublication(
                graph_id="delivery-process", revision=1, definition=target,
                digest=persisted_content_digest(target), author_id=ACTOR,
            ))
        with self.assertRaisesRegex(PermissionError, "owner's individual web admission"):
            await self.admitted(graph)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(AgentGraphAdmission, "run"))

        for field, invalid in (("artifact_id", "foreign"), ("project_id", "group/project"),
                               ("process_revision", 0), ("external_decision", None)):
            altered = terminal_delivery_graph()
            next(node for node in altered["nodes"] if node["id"] == "gate")["delivery"][field] = invalid
            with self.subTest(field=field), self.assertRaises(ValidationError):
                AgentGraphDefinition.model_validate(altered)

        nonterminal = terminal_delivery_graph()
        nonterminal["nodes"].append(evidence_graph().model_dump(mode="json")["nodes"][-1])
        next(edge for edge in nonterminal["edges"] if edge["id"] == "gate-apply")["target_node_id"] = "apply"
        nonterminal["edges"].append({
            "id": "apply-end", "source_node_id": "apply", "on_outcome": "done", "target_node_id": None,
        })
        with self.assertRaises(ValidationError):
            AgentGraphDefinition.model_validate(nonterminal)

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-decision-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone",
            database_schema="",
            default_model=MODEL,
            model_routes=[
                InferenceRoute(alias=MODEL, model=MODEL, transport="litellm"),
                InferenceRoute(alias=ALTERNATE, model=ALTERNATE, transport="litellm"),
            ],
        )
        self.settings.provision_models((MODEL, ALTERNATE))
        self.database = Database(self.settings, self.security)
        self.graphs = self.database.graphs
        self.objects = ObjectStore(self.settings, self.security)
        self.stores = NativeStores(self.settings)
        await self.stores.start()
        await asyncio.to_thread(
            make_agent,
            self.settings, self.database, self.stores, self.objects,
            models={MODEL: TestModel(), ALTERNATE: TestModel()},
        )
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(
                id=ACTOR, username="admin", display_name="Admin", password="unused",
                role="admin", enabled=True, auth_version=1,
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id=ACTOR, model=MODEL,
                visibility="private", surface="web", status="running",
            ))

    async def asyncTearDown(self):
        await self.stores.close()
        await self.database.engine.dispose()

    async def admitted(self, definition=None, turn_id="run", *, parameters=None):
        definition = definition or evidence_graph()
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, ACTOR)
            draft = await self.graphs.save(definition, 0, actor, transaction=db)
            publication = await self.graphs.publish(definition.id, draft.version, actor, transaction=db)
            await self.graphs.select(db, publication.graph, session_id="session")
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id=turn_id, session_id="session", actor_id=ACTOR, model=MODEL,
                status="queued", request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal(f"Plan task {turn_id}"),
                workflow_id=f"workflow-{turn_id}", connections="[]",
            ))
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = turn_id
            if parameters is not None:
                record_inputs(
                    self.database, db, await db.get(Turn, turn_id),
                    LaunchInputs(parameters=parameters), start_instance=True,
                )
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, ACTOR)
            turn = await db.get(Turn, turn_id)
            revision, manifest, _target = await self.graphs.resolve(db, actor, "session", None, None)
            await self.graphs.admit(db, turn, revision, manifest)
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope(
                "session", turn_id, ACTOR, MODEL,
                visibility="private", surface="web", graph=binding,
            )
            admission = await db.get(AgentGraphAdmission, turn_id)
            models, tools = await self.graphs.authority_footprint(db, admission)
            policy = GraphAuthorityPolicy(
                models=tuple(sorted(models)), tools=tuple(sorted(tools)), grants=(),
                capability_pins=self.graphs.capability_pins(tuple(sorted(tools))),
                deadline=min(
                    datetime.fromisoformat(admission.deadline),
                    datetime.now(UTC) + timedelta(minutes=30),
                ),
                visits=32, transitions=32, model_steps=32, inference_requests=32,
                tool_calls=32, output_bytes=262144,
            )
            authority = await self.graphs.admit_root_authority(db, admission, scope, policy)
            turn.status = "running"
            admitted = replace(scope, authority_id=authority.id)
        await self.database.prepare(turn_id)
        return admitted

    async def prepare(self, ordinal, turn_id="run"):
        prepared = await self.database.prepare(turn_id, root_visit=ordinal)
        return await self.graphs.begin(prepared, self.objects)

    async def settle(self, scope, outcome, data, *, artifacts=()):
        return await self.settle_result(
            scope, NodeResult(
                outcome=outcome, summary=f"{scope.graph.node_id} {outcome}.",
                data=data, artifacts=artifacts,
            ),
        )

    async def settle_result(self, scope, result):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode()
        return await self.graphs.complete(scope, result, conversation, self.objects)

    async def record(self, scope, outcome, reason="Reviewed the exact version."):
        from taskonaut.agent_graph_evidence import decider_gate, record_decision, subject_version

        async with self.database.sessions.begin() as db:
            await self.database.authorize_scope(scope, db=db)
            _admission, definition, _routes = await self.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            gate = decider_gate(definition, scope.graph.node_id)
            version = await subject_version(db, self.database, scope, definition, gate)
            identity, record = await record_decision(
                db, self.database, scope, definition, gate, version, outcome, reason,
            )
        return identity, version.digest, record

    async def reviews_ready(self, scope):
        """Settle the author and leave both reviewer visits open."""
        visit = await self.prepare(1)
        await self.settle(visit.scope, "ready", {"plan": "Plan v1"})
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, (2, 3))
        review_a = await self.prepare(2)
        review_b = await self.prepare(3)
        return visit, review_a, review_b

    async def evidence_stop_order(self, *, child_first):
        await self.admitted()
        _, child, _ = await self.reviews_ready(None)
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(AgentGraphDefault, "session:session"))
            actor = await db.get(User, ACTOR)
            # Ensure the actual isolated child sorts after the root.
            (await db.get(Turn, "run")).created_at = "2026-01-01T00:00:00+00:00"
            (await db.get(Turn, child.scope.turn_id)).created_at = "2099-01-02T00:00:00+00:00"
        if child_first:
            await self.database.stopped(child.scope.turn_id)
            async with self.database.sessions() as db:
                self.assertEqual((await db.get(AgentGraphRun, "run")).state, "active")
                self.assertEqual((await db.get(Session, "session")).active_turn, "run")
                self.assertEqual((await self.graphs.status(db, "run")).state, "active")
                self.assertEqual((await self.graphs.status(db, child.scope.turn_id)).state, "stopped")
            with self.assertRaises(HTTPException) as active:
                await self.graphs.retire("decision-graph", actor)
            self.assertEqual(active.exception.status_code, 409)
        await self.database.stop(actor, "session")
        async with self.database.sessions() as db:
            self.assertEqual((await self.graphs.status(db, "run")).state, "stopped")
            self.assertEqual((await db.get(AgentGraphRun, "run")).state, "active")
        await self.database.stopped("run")
        if not child_first:
            await self.database.stopped(child.scope.turn_id)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "run")).state, "stopped")
            self.assertIsNone((await db.get(Session, "session")).active_turn)
            self.assertIsNotNone(await db.get(AgentGraphAdmission, child.scope.turn_id))
        await self.graphs.retire("decision-graph", actor)

    async def test_evidence_child_acknowledged_before_root(self):
        await self.evidence_stop_order(child_first=True)

    async def test_evidence_child_acknowledged_after_root(self):
        await self.evidence_stop_order(child_first=False)

    async def route_task(self, kind, expected_outcome, *, rework=None):
        await self.admitted(routed_evidence_graph(rework=rework), parameters={"task_kind": kind})
        route = await self.prepare(1)
        decision = await self.graphs.execute_condition(route.scope, route.scope.turn_id)
        self.assertEqual(decision.outcome, expected_outcome)
        await self.settle_result(route.scope, decision)
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, (2,))
        return await self.prepare(2)

    async def test_declared_bug_route_activates_diagnosis_before_its_review(self):
        diagnosis = await self.route_task("bug", "true")
        self.assertEqual(diagnosis.scope.graph.node_id, "author")
        await self.settle(diagnosis.scope, "ready", {"plan": "Observed reproduction."})
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(
            {(await self.prepare(ordinal)).scope.graph.node_id for ordinal in frontier.ready_visits},
            {"review_a", "review_b"},
        )

    async def test_declared_feature_route_never_admits_diagnosis_or_review(self):
        plan = await self.route_task("feature", "false")
        self.assertEqual(plan.scope.graph.node_id, "feature_plan")
        await self.settle(plan.scope, "done", {})
        self.assertEqual((await self.graphs.frontier("run", self.objects)).status, "completed")
        receipts = await self.graphs.terminal_receipts("run", self.objects)
        self.assertEqual([receipt.binding.node_id for receipt in receipts], ["feature_plan"])

    async def test_bounded_rework_keeps_upstream_and_requires_a_new_review(self):
        from taskonaut.agent_graph_rework import final_gate_visit

        author = await self.route_task(
            "bug", "true", rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2),
        )
        await self.settle(author.scope, "ready", {"plan": "Original plan"})

        async def review_current(*, reason, content):
            frontier = await self.graphs.frontier("run", self.objects)
            self.assertEqual(len(frontier.ready_visits), 2)
            a, b = [await self.prepare(ordinal) for ordinal in frontier.ready_visits]
            self.assertNotEqual(a.scope.session_id, b.scope.session_id)
            self.assertIn(content, a.prompt)
            await self.record(a.scope, "accepted")
            await self.record(b.scope, "changes_requested", reason)
            await self.settle(a.scope, "done", {})
            await self.settle(b.scope, "done", {})
            [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
            gate = await self.prepare(ordinal)
            result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
            self.assertEqual(result.outcome, "blocked")
            await self.settle_result(gate.scope, result)
            return gate, result

        first, rejected = await review_current(reason="Name the missing check.", content="Original plan")
        # A lost completion acknowledgment may not reserve another attempt.
        await self.settle_result(first.scope, rejected)
        [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
        retry = await self.prepare(ordinal)
        self.assertEqual(retry.scope.graph.node_id, "author")
        self.assertIn("Name the missing check.", retry.prompt)
        self.assertNotIn("Original plan", retry.prompt)
        self.assertIsNone(retry.conversation)
        # Byte-identical output still needs decisions from this attempt.
        await self.settle(retry.scope, "ready", {"plan": "Original plan"})
        second, result = await review_current(reason="The check is still unproven.", content="Original plan")
        self.assertNotEqual(rejected.data["version"], result.data["version"])
        self.assertTrue(all(item["visit"] > first.scope.graph.visit for item in result.data["decisions"]))
        self.assertEqual((await self.graphs.frontier("run", self.objects)).status, "completed")
        [receipt] = await self.graphs.terminal_receipts("run", self.objects)
        self.assertEqual(receipt.ordinal, second.scope.graph.visit)
        self.assertIn("attempt limit", receipt.summary)
        self.assertIn("The check is still unproven.", receipt.summary)
        async with self.database.sessions() as db:
            nodes = list(await db.scalars(select(AgentGraphVisit.node_id).order_by(AgentGraphVisit.ordinal)))
            _, definition, _ = await self.graphs.definition_for(db, "run")
            retained = await final_gate_visit(db, self.database, definition, "run", "gate")
            self.assertIsNotNone(retained)
            self.assertEqual(retained.ordinal, second.scope.graph.visit)
        self.assertEqual(nodes.count("route"), 1)
        self.assertEqual(nodes.count("author"), 2)
        self.assertNotIn("apply", nodes)

    async def reject_parallel_gates(self, *, overlap=False):
        await self.admitted(parallel_rework_graph(overlap=overlap))
        entry = await self.prepare(1)
        await self.settle_result(entry.scope, await self.graphs.execute_condition(entry.scope, "run"))
        for ordinal in (await self.graphs.frontier("run", self.objects)).ready_visits:
            author = await self.prepare(ordinal)
            key = "other_plan" if author.scope.graph.node_id.startswith("other_") else "plan"
            await self.settle(author.scope, "ready", {key: "A plan"})
        for ordinal in (await self.graphs.frontier("run", self.objects)).ready_visits:
            review = await self.prepare(ordinal)
            await self.record(review.scope, "changes_requested", "Check the plan.")
            await self.settle(review.scope, "done", {})
        gates = (await self.graphs.frontier("run", self.objects)).ready_visits
        self.assertEqual(len(gates), 2)
        for ordinal in gates:
            gate = await self.prepare(ordinal)
            await self.settle_result(gate.scope, await self.graphs.execute_evidence_gate(gate.scope, "run"))

    async def test_parallel_rejections_can_share_one_visit_cutoff(self):
        await self.reject_parallel_gates()
        retried = (await self.graphs.frontier("run", self.objects)).ready_visits
        self.assertEqual(
            {(await self.prepare(ordinal)).scope.graph.node_id for ordinal in retried},
            {"author", "other_author"},
        )

    async def test_superseded_rejection_does_not_spend_a_rework_attempt(self):
        await self.reject_parallel_gates(overlap=True)
        [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
        retry = await self.prepare(ordinal)
        self.assertEqual(retry.scope.graph.node_id, "author")
        await self.settle(retry.scope, "ready", {"plan": "A verified plan"})
        reviewers = (await self.graphs.frontier("run", self.objects)).ready_visits
        self.assertEqual(len(reviewers), 4)
        for ordinal in reviewers:
            review = await self.prepare(ordinal)
            if review.scope.graph.node_id.startswith("other_"):
                await self.record(review.scope, "changes_requested", "Fix the other plan.")
            else:
                await self.record(review.scope, "accepted")
            await self.settle(review.scope, "done", {})
        gates = (await self.graphs.frontier("run", self.objects)).ready_visits
        self.assertEqual(len(gates), 2)
        for ordinal in gates:
            gate = await self.prepare(ordinal)
            await self.settle_result(gate.scope, await self.graphs.execute_evidence_gate(gate.scope, "run"))
        ready = [await self.prepare(ordinal) for ordinal in (await self.graphs.frontier("run", self.objects)).ready_visits]
        self.assertEqual({visit.scope.graph.node_id for visit in ready}, {"apply", "other_author"})
        other = next(visit for visit in ready if visit.scope.graph.node_id == "other_author")
        self.assertIn("Fix the other plan.", other.prompt)

    async def test_rework_waits_for_allocated_dependents(self):
        original = evidence_graph(rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2))
        graph = AgentGraphDefinition.model_validate({
            **original.model_dump(),
            "nodes": (*original.nodes, agent("side", ("done",))),
            "edges": (*original.edges,
                      AgentEdge(id="author-side", source_node_id="author", on_outcome="ready", target_node_id="side"),
                      AgentEdge(id="side-end", source_node_id="side", on_outcome="done", target_node_id=None)),
        })
        await self.admitted(graph)
        author = await self.prepare(1)
        await self.settle(author.scope, "ready", {"plan": "A plan"})
        side = None
        for ordinal in (await self.graphs.frontier("run", self.objects)).ready_visits:
            step = await self.prepare(ordinal)
            if step.scope.graph.node_id == "side":
                side = step
            else:
                await self.record(step.scope, "changes_requested", "Add verification.")
                await self.settle(step.scope, "done", {})
        self.assertIsNotNone(side)
        ready = (await self.graphs.frontier("run", self.objects)).ready_visits
        [ordinal] = [n for n in ready if n != side.scope.graph.visit]
        gate = await self.prepare(ordinal)
        await self.settle_result(gate.scope, await self.graphs.execute_evidence_gate(gate.scope, "run"))
        waiting = await self.graphs.frontier("run", self.objects)
        self.assertEqual(waiting.ready_visits, (side.scope.graph.visit,))
        await self.settle(side.scope, "done", {})
        [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
        self.assertEqual((await self.prepare(ordinal)).scope.graph.node_id, "author")

    async def test_rework_cannot_finish_without_visiting_the_rejecting_gate(self):
        original = evidence_graph(rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2))
        graph = AgentGraphDefinition.model_validate({
            **original.model_dump(),
            "nodes": (original.nodes[0].model_copy(update={"outcomes": ("ready", "stop")}), *original.nodes[1:]),
            "edges": (*original.edges,
                      AgentEdge(id="author-stop", source_node_id="author", on_outcome="stop", target_node_id=None)),
        })
        await self.admitted(graph)
        _author, a, b = await self.reviews_ready(None)
        for review in (a, b):
            await self.record(review.scope, "changes_requested", "Add verification.")
            await self.settle(review.scope, "done", {})
        [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
        gate = await self.prepare(ordinal)
        await self.settle_result(gate.scope, await self.graphs.execute_evidence_gate(gate.scope, "run"))
        [ordinal] = (await self.graphs.frontier("run", self.objects)).ready_visits
        author = await self.prepare(ordinal)
        await self.settle(author.scope, "stop", {"plan": "An unpublished revision."})
        blocked = await self.graphs.frontier("run", self.objects)
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.ready_visits, ())
        self.assertIn("gate", blocked.reason)

    async def test_two_of_two_accepted_decisions_approve_the_exact_version(self):
        await self.admitted()
        _start, review_a, review_b = await self.reviews_ready(None)

        identity_a, digest_a, _ = await self.record(review_a.scope, "accepted")
        identity_b, digest_b, _ = await self.record(review_b.scope, "accepted")
        self.assertEqual(digest_a, digest_b)
        self.assertNotEqual(identity_a, identity_b)
        # Repeating the same decision is idempotent and adds no new record.
        repeat, _, _ = await self.record(review_a.scope, "accepted")
        self.assertEqual(repeat, identity_a)

        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, (4,))
        gate = await self.prepare(4)
        self.assertEqual(gate.scope.graph.node_id, "gate")
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "approved")
        self.assertEqual(result.data["version"], digest_a)
        self.assertEqual(result.data["approved"], {"plan": "Plan v1"})
        self.assertEqual({item["decider"] for item in result.data["decisions"]}, {"review_a", "review_b"})
        self.assertEqual({item["actor_id"] for item in result.data["decisions"]}, {ACTOR})
        self.assertEqual(result.data["reasons"], [])
        # A second evaluation reads the same retained decisions.
        again = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(again.data, result.data)

        await self.settle_result(gate.scope, result)
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, (5,))
        apply = await self.prepare(5)
        self.assertIn("Plan v1", apply.prompt)

    async def test_missing_reviewer_prevents_retry_despite_one_rejection(self):
        await self.admitted(evidence_graph(rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2)))
        _start, review_a, review_b = await self.reviews_ready(None)
        await self.record(review_a.scope, "changes_requested", "Add verification.")
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual(result.data["approved"], {})
        codes = [item["code"] for item in result.data["reasons"]]
        self.assertIn("decision_missing", codes)
        self.assertIn("decisions_insufficient", codes)
        await self.settle_result(gate.scope, result)
        self.assertEqual((await self.graphs.frontier("run", self.objects)).status, "completed")

    async def test_changes_requested_blocks_even_with_enough_approvals(self):
        graph = evidence_graph(required=1)
        await self.admitted(graph)
        _start, review_a, review_b = await self.reviews_ready(None)
        await self.record(review_a.scope, "accepted")
        question = "Which user action should the test verify?"
        await self.record(review_b.scope, "changes_requested", question)
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual(result.data["reasons"][0]["code"], "changes_requested")
        await self.settle_result(gate.scope, result)
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, ())
        [terminal] = await self.graphs.terminal_receipts("run", self.objects)
        self.assertEqual(terminal.output, result)
        self.assertIn(question, terminal.summary)

    async def test_changed_reviewed_version_invalidates_earlier_decisions(self):
        await self.admitted()
        _start, review_a, review_b = await self.reviews_ready(None)
        _, digest_a, _ = await self.record(review_a.scope, "accepted")
        _, digest_b, _ = await self.record(review_b.scope, "accepted")
        self.assertEqual(digest_a, digest_b)
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        # A different retained plan is another version: earlier decisions no longer apply.
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("run", 1))
            visit.output = self.database.security.seal(NodeResult(
                outcome="ready", summary="Plan v2.", data={"plan": "Plan v2"},
            ).model_dump_json())
            visit.output_digest = persisted_content_digest(self.database.security.unseal(visit.output))
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual(result.data["decisions"], [])
        self.assertNotEqual(result.data["version"], digest_a)
        self.assertIn("decision_missing", [item["code"] for item in result.data["reasons"]])

    async def test_gate_includes_exact_report_context_before_reviews_and_invalidates_changed_report(self):
        from taskonaut.agent_graph_evidence import decision_state, subject_version

        graph = evidence_graph()
        definition = {
            **graph.model_dump(mode="json"),
            "nodes": (*graph.nodes, agent("source", ("ready",), outputs=("report",))),
            "edges": (
                *graph.edges,
                AgentEdge(id="author-source", source_node_id="author", on_outcome="ready", target_node_id="source"),
                AgentEdge(id="source-ready", source_node_id="source", on_outcome="ready", target_node_id=None),
            ),
            "artifact_outputs": (
                *graph.artifact_outputs, GraphArtifactOutput(id="report", node_id="source", name="report.json", type="json"),
            ),
            "needs": (*graph.needs, GraphNeed(node_id="gate", source_node_id="source", artifact_ids=("report",))),
        }
        with self.assertRaisesRegex(ValueError, "context prerequisites: source"):
            AgentGraphDefinition.model_validate(definition)
        graph = AgentGraphDefinition.model_validate({
            **definition, "needs": (
                *definition["needs"],
                GraphNeed(node_id="review_a", source_node_id="source"),
                GraphNeed(node_id="review_b", source_node_id="source"),
            ),
        })
        await self.admitted(graph)
        author = await self.prepare(1)
        plan = "Adjust the fixture."
        report = {"revision": "a" * 40}
        await self.settle(author.scope, "ready", {"plan": plan})
        source_frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(len(source_frontier.ready_visits), 1)
        source = await self.prepare(source_frontier.ready_visits[0])
        self.assertEqual(source.scope.graph.node_id, "source")
        await self.settle(source.scope, "ready", {"report": report})
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(len(frontier.ready_visits), 2)
        a, b = [await self.prepare(ordinal) for ordinal in frontier.ready_visits]
        async with self.database.sessions() as db:
            version = await subject_version(db, self.database, a.scope, graph, graph.node("gate"))
        self.assertEqual(json.loads(decision_state(version)), {
            "artifacts": {"plan": plan}, "criteria": {"graph_outputs": {"report": report}},
        })
        for reviewer in (a, b):
            _, digest, _ = await self.record(reviewer.scope, "accepted")
            self.assertEqual(digest, version.digest)
            await self.settle(reviewer.scope, "done", {})
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("run", source.scope.graph.visit))
            changed = NodeResult(
                outcome="ready", summary="Report changed.", data={"report": {"revision": "b" * 40}},
            ).model_dump_json()
            visit.output = self.database.security.seal(changed)
            visit.output_digest = persisted_content_digest(changed)
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(len(frontier.ready_visits), 1)
        gate = await self.prepare(frontier.ready_visits[0])
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual((result.outcome, result.data["decisions"]), ("blocked", []))
        self.assertNotEqual(result.data["version"], version.digest)

    async def test_a_failed_context_producer_blocks_the_frontier_without_starting_reviewers(self):
        graph = evidence_graph()
        source = ConditionNode(
            id="source", label="Context producer", predicate="False",
            outcomes=("true", "false", "missing", "error"), outputs=("report",),
        )
        graph = AgentGraphDefinition.model_validate({
            **graph.model_dump(mode="json"),
            "nodes": (*graph.nodes, source),
            "edges": (
                *graph.edges,
                AgentEdge(id="author-source", source_node_id="author", on_outcome="ready", target_node_id="source"),
                *(AgentEdge(id=f"source-{result}", source_node_id="source", on_outcome=result, target_node_id=None)
                  for result in source.outcomes),
            ),
            "artifact_outputs": (
                *graph.artifact_outputs, GraphArtifactOutput(id="report", node_id="source", name="report.json", type="json"),
            ),
            "needs": (
                *graph.needs, GraphNeed(node_id="gate", source_node_id="source", artifact_ids=("report",)),
                *(GraphNeed(node_id=reviewer, source_node_id="source") for reviewer in graph.node("gate").deciders),
            ),
        })
        await self.admitted(graph)
        author = await self.prepare(1)
        await self.settle(author.scope, "ready", {"plan": "Adjust the fixture."})
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(len(frontier.ready_visits), 1)
        context = await self.prepare(frontier.ready_visits[0])
        self.assertEqual(context.scope.graph.node_id, "source")
        await self.settle(context.scope, "error", {})
        blocked = await self.graphs.frontier("run", self.objects)
        self.assertEqual((blocked.status, blocked.ready_visits), ("blocked", ()))
        self.assertIn("review_a <- source", blocked.reason)

    def test_reviewers_require_approval_of_gated_context_not_only_gate_completion(self):
        from taskonaut.agent_graph_plan import build_plan, visit_readiness

        graph = parallel_rework_graph()
        graph = AgentGraphDefinition.model_validate({
            **graph.model_dump(mode="json"),
            "needs": (
                *graph.needs,
                GraphNeed(node_id="other_gate", source_node_id="author", artifact_ids=("plan",)),
                GraphNeed(node_id="other_gate", source_node_id="gate"),
                *(GraphNeed(node_id=reviewer, source_node_id=producer)
                  for reviewer in graph.node("other_gate").deciders for producer in ("author", "gate")),
            ),
        })
        outcomes = {"author": "ready", "other_author": "ready"}
        present = {"plan", "other_plan"}
        for outcome, expected in (("blocked", "wait"), ("approved", "ready")):
            with self.subTest(outcome=outcome):
                readiness = visit_readiness(graph, "other_review_a", outcomes={**outcomes, "gate": outcome}, artifacts=present)
                self.assertEqual(readiness.state, expected)
                plan = build_plan(graph, "start", {"gate": outcome})
                other = next(node for node in plan.nodes if node.node_id == "other_review_a")
                self.assertEqual(other.state, "blocked" if expected == "wait" else "planned")
                if expected == "wait":
                    self.assertEqual(tuple(wait.source_node_id for wait in readiness.waits), ("gate",))

    async def test_foreign_run_decision_is_not_counted(self):
        await self.admitted()
        _start, review_a, review_b = await self.reviews_ready(None)
        _, digest, record = await self.record(review_a.scope, "accepted")
        from taskonaut.agent_graph_evidence import (
            EVIDENCE_EVENT_KIND,
            DecisionRecord,
            decision_identity,
        )
        from taskonaut.models import Event

        foreign = DecisionRecord.model_validate({
            **record.model_dump(mode="json"),
            "decider": "review_b", "visit": 3, "turn_id": "other-run",
        })
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="other-run", session_id="session", actor_id=ACTOR, model=MODEL,
                status="running", request_key="other-run", request_fingerprint="other-run",
                prompt=self.database.security.seal("Other run"), workflow_id="other-workflow",
                connections="[]",
            ))
            await db.flush()
            db.add(Event(
                session_id="session", turn_id="other-run", kind=EVIDENCE_EVENT_KIND,
                identity=decision_identity("other-run", "gate", digest, "review_b"),
                content=self.database.security.seal(foreign.model_dump_json()),
            ))
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual([item["decider"] for item in result.data["decisions"]], ["review_a"])
        self.assertEqual(
            [item for item in result.data["reasons"] if item["code"] == "decision_missing"],
            [{"code": "decision_missing", "decider": "review_b"}],
        )

    async def test_approved_gate_opens_one_isolated_execution_with_scoped_files(self):
        from taskonaut.agent_graph_artifacts import (
            approved_gate_version,
            read_scoped_file,
            write_declared_file,
        )
        from taskonaut.agent_graph_evidence_session import evidence_session
        from taskonaut.contracts import NewMessage

        graph = evidence_graph(criteria=True)
        graph = AgentGraphDefinition.model_validate({
            **graph.model_dump(),
            "artifact_outputs": (
                {"id": "plan", "node_id": "author", "name": "plan.md", "type": "file"},
                {"id": "patch", "node_id": "apply", "name": "patch.txt", "type": "file"},
            ),
        })
        await self.admitted(graph)
        start = await self.prepare(1)
        plan = await write_declared_file(self.database, self.objects, start.scope, "plan", "Approved plan")
        await self.settle(start.scope, "ready", {"plan": plan.id}, artifacts=(plan.id,))
        await self.graphs.frontier("run", self.objects)
        review_a, review_b = await self.prepare(2), await self.prepare(3)
        self.assertEqual(len({start.scope.session_id, review_a.scope.session_id, review_b.scope.session_id}), 3)
        self.assertIn("Plan task run", review_a.prompt)  # Explicitly selected as criteria.
        self.assertIsNone(review_a.conversation)
        self.assertIsNone(review_b.workspace)
        content, _ = await read_scoped_file(self.database, self.objects, review_a.scope, plan.id)
        self.assertEqual(content, b"Approved plan")
        with self.assertRaises(PermissionError):
            await write_declared_file(self.database, self.objects, review_a.scope, "patch", "Unapproved change")
        await self.record(review_a.scope, "accepted")
        await self.record(review_b.scope, "accepted")
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "approved")
        await self.settle_result(gate.scope, result)
        await self.graphs.frontier("run", self.objects)

        apply = await self.prepare(5)
        async with self.database.sessions() as db:
            subject = await approved_gate_version(
                db, self.database, apply.scope, graph, graph.node("gate"),
            )
        self.assertEqual(subject.digest, result.data["version"])
        self.assertEqual(subject.values, {"plan": plan.id})
        self.assertEqual(subject.artifact_digests, {"plan": plan.content_hash or plan.digest})
        again = await self.prepare(5)
        self.assertEqual(apply.scope, again.scope)
        self.assertNotIn(apply.scope.session_id, {start.scope.session_id, review_a.scope.session_id, review_b.scope.session_id})
        self.assertIsNone(apply.workspace)
        self.assertIsNone(apply.conversation)
        self.assertNotIn("Plan task run", apply.prompt)
        self.assertIn(plan.id, apply.prompt)
        self.assertEqual((await read_scoped_file(self.database, self.objects, apply.scope, plan.id))[0], b"Approved plan")
        async with self.database.sessions() as db:
            child = await db.get(Session, apply.scope.session_id)
            turn = await db.get(Turn, apply.scope.turn_id)
            visit = await db.get(AgentGraphVisit, ("run", 5))
            receipt = await evidence_session(db, self.database, visit)
            actor = await db.get(User, ACTOR)
        self.assertEqual((child.visibility, child.status), ("private", "running"))
        self.assertIsNone(child.workspace)
        self.assertEqual((turn.parent_turn, turn.session_id), ("run", apply.scope.session_id))
        self.assertEqual(receipt.gate_versions, {"gate": result.data["version"]})
        self.assertIsNone(await self.database.claim_next())
        with self.assertRaises(HTTPException) as rejection:
            await self.database.submit(actor, child.id, NewMessage(prompt="another task", request_key="extra"))
        self.assertEqual(rejection.exception.status_code, 403)
        forged = replace(apply.scope, session_id=review_a.scope.session_id)
        with self.assertRaises(PermissionError):
            await self.database.authorize_scope(forged)
        patch = await write_declared_file(self.database, self.objects, apply.scope, "patch", "Authorized change")
        await self.settle(apply.scope, "done", {"patch": patch.id}, artifacts=(patch.id,))
        self.assertEqual((await self.graphs.frontier("run", self.objects)).status, "completed")
        async with self.database.sessions() as db:
            child = await db.get(Session, apply.scope.session_id)
            self.assertEqual(child.status, "completed")
            self.assertIsNone(child.active_turn)

    async def test_evidence_child_observes_maintenance_without_parking_root(self):
        await self.admitted()
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "run")
            root.workflow_id = TurnWorkflow.turn_workflow_id("run")
            db.add(ProductDrainState(id=1, generation=2, paused=True))
        _start, review, other = await self.reviews_ready(None)
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        runtime = SimpleNamespace(product_drain=service, database=self.database, security=self.security)
        info = SimpleNamespace(
            workflow_id=TurnWorkflow.root_visit_workflow_id("run", review.scope.graph.visit),
            workflow_run_id="history",
        )
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            decision = await maintenance_boundary("run", "node", review.scope)
            self.assertEqual((decision.generation, decision.paused), (2, True))
            for scope in (other.scope, replace(review.scope, session_id=other.scope.session_id)):
                with self.assertRaises(PermissionError):
                    await maintenance_boundary("run", "node", scope)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(ProductDrainReceipt, ("run", 2)))

    async def test_history_continues_the_owned_evidence_child_across_two_segments(self):
        await self.admitted()
        _start, review, other = await self.reviews_ready(None)
        scope = review.scope
        checkpoint = AgentCheckpoint(
            prepared=review,
            conversation=ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=scope.conversation_id),
            ).decode(),
            workspace=None, run_step=4, output_retries_used=1,
        )
        runtime = SimpleNamespace(
            database=self.database, security=self.security, objects=self.objects, product_inference=None,
        )
        info = SimpleNamespace(workflow_id=TurnWorkflow.root_visit_workflow_id("run", scope.graph.visit))
        identities = set()
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            for segment in (1, 2):
                saved = await save_history_checkpoint(checkpoint)
                self.assertIsNotNone(saved.reference)
                checkpoint = await load_history_checkpoint("run", saved.reference)
                self.assertEqual(checkpoint.prepared.scope, replace(scope, history_segment=segment))
                self.assertEqual((checkpoint.run_step, checkpoint.output_retries_used), (4, 1))
                identities.add(f"history_segment:{checkpoint.prepared.scope.root_run_id}")
                duplicate = await load_history_checkpoint("run", saved.reference)
                self.assertEqual(duplicate.prepared.scope, checkpoint.prepared.scope)
            for not_root in ("other-root", scope.turn_id):
                with self.assertRaises(PermissionError):
                    await load_history_checkpoint(not_root, saved.reference)
            info.workflow_id = TurnWorkflow.root_visit_workflow_id("run", other.scope.graph.visit)
            with self.assertRaises(PermissionError):
                await load_history_checkpoint("run", saved.reference)
        async with self.database.sessions() as db:
            events = await db.scalars(select(Event).where(Event.kind == "history_segment"))
            self.assertEqual({(event.identity, event.turn_id) for event in events},
                             {(identity, scope.turn_id) for identity in identities})
            self.assertEqual(len(identities), 2)

    async def test_blocked_gate_cannot_open_an_execution(self):
        await self.admitted()
        _start, review_a, review_b = await self.reviews_ready(None)
        await self.record(review_a.scope, "accepted")
        await self.settle(review_a.scope, "done", {})
        await self.settle(review_b.scope, "done", {})
        await self.graphs.frontier("run", self.objects)
        gate = await self.prepare(4)
        result = await self.graphs.execute_evidence_gate(gate.scope, gate.scope.turn_id)
        self.assertEqual(result.outcome, "blocked")
        await self.settle_result(gate.scope, result)
        frontier = await self.graphs.frontier("run", self.objects)
        self.assertEqual(frontier.ready_visits, ())
        with self.assertRaises(PermissionError):
            await self.prepare(5)


    async def test_author_and_producer_visits_cannot_record_a_decision(self):
        await self.admitted()
        start = await self.prepare(1)
        from taskonaut.agent_graph_evidence import decider_gate

        async with self.database.sessions.begin() as db:
            _admission, definition, _routes = await self.graphs.definition_for(db, "run")
            with self.assertRaises(PermissionError):
                decider_gate(definition, start.scope.graph.node_id)
            with self.assertRaises(PermissionError):
                decider_gate(definition, "apply")
        with self.assertRaises(PermissionError):
            await self.record(start.scope, "accepted")

    async def test_criteria_change_breaks_version_binding(self):
        graph = evidence_graph(required=1, criteria=True)
        await self.admitted(graph)
        _start, review_a, _review_b = await self.reviews_ready(None)
        _, digest, _ = await self.record(review_a.scope, "accepted")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "run")
            turn.prompt = self.database.security.seal("Plan task with changed criteria")
        from taskonaut.agent_graph_evidence import decider_gate, subject_version

        async with self.database.sessions.begin() as db:
            _admission, definition, _routes = await self.graphs.definition_for(db, "run")
            gate = decider_gate(definition, review_a.scope.graph.node_id)
            changed = await subject_version(db, self.database, review_a.scope, definition, gate)
        self.assertNotEqual(changed.digest, digest)

    async def test_contract_rejects_self_review_unordered_gate_and_unguarded_read(self):
        original = evidence_graph()
        self_author = original.model_copy(update={"entry_node_id": "review_a"})
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(self_author.model_dump(mode="json"))

        unordered = original.model_dump(mode="json")
        unordered["needs"] = [need for need in unordered["needs"]
                              if not (need["node_id"] == "gate" and need["source_node_id"] == "review_b")]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(unordered)

        unguarded = original.model_dump(mode="json")
        unguarded["needs"] = [
            need for need in unguarded["needs"]
            if not (need["node_id"] == "apply" and need["source_node_id"] == "gate")
        ]
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(unguarded)

        too_many = original.model_dump(mode="json")
        too_many["nodes"][3]["required_decisions"] = 3
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(too_many)

    async def test_distinct_model_policy_is_enforced_by_the_contract(self):
        same = evidence_graph(distinct_model=True).model_dump(mode="json")
        same["nodes"][1]["selection"]["model"] = MODEL
        with self.assertRaises(ValueError):
            AgentGraphDefinition.model_validate(same)
        # A different reviewer model satisfies the authored policy.

        await self.admitted(evidence_graph(distinct_model=True))
        _start, review_a, _review_b = await self.reviews_ready(None)
        await self.record(review_a.scope, "accepted")

    async def test_capability_is_scoped_and_node_policy_allows_the_host_tool(self):
        capability = EvidenceGateCapability(self.database)
        definitions = [ToolDefinition(name=EVIDENCE_TOOL), ToolDefinition(name="read_file")]
        graph_scope = RunScope("session", "run", ACTOR, MODEL, graph=object())
        plain_scope = RunScope("session", "run", ACTOR, MODEL)
        self.assertEqual(
            [tool.name for tool in await capability.prepare_tools(
                __import__("types").SimpleNamespace(deps=plain_scope), definitions,
            )],
            ["read_file"],
        )
        self.assertEqual(
            [tool.name for tool in await capability.prepare_tools(
                __import__("types").SimpleNamespace(deps=graph_scope), definitions,
            )],
            [EVIDENCE_TOOL, "read_file"],
        )
        node = agent("review_a", ("done",))
        self.assertTrue(permits(node, graph_scope, definitions[0]))
        self.assertFalse(permits(DeterministicNode(
            id="worker", label="Worker", outcomes=("success",), operation="op", grant_id="grant",
        ), graph_scope, definitions[0]))

    async def test_distinct_reviewer_rejects_an_alias_for_the_same_model(self):
        from fastapi import HTTPException

        self.settings.model_routes = [
            InferenceRoute(alias=alias, model=MODEL, transport="litellm") for alias in (MODEL, ALTERNATE)
        ]
        self.settings.provision_models((MODEL,))
        async with self.database.sessions() as db:
            actor = await db.get(User, ACTOR)
        with self.assertRaises(HTTPException) as rejection:
            self.graphs.validate(evidence_graph(distinct_model=True), actor)
        self.assertEqual(rejection.exception.status_code, 422)
        self.assertIn("different upstream model", rejection.exception.detail)

    async def test_flash_thinking_is_allowed_for_agents_but_not_for_forced_evidence_deciders(self):
        self.settings.model_routes = [
            *self.settings.model_routes,
            InferenceRoute(alias="flash", model="deepseek-flash", transport="litellm",
                           supported_efforts=("none", "high", "max"),
                           supports_forced_tool_choice_with_thinking=False),
        ]
        self.settings.provision_models((MODEL, ALTERNATE, "deepseek-flash"))
        async with self.database.sessions() as db:
            actor = await db.get(User, ACTOR)

        graph = evidence_graph()
        author = graph.node("author").model_copy(update={"selection": ModelSelection(model="flash", effort="high")})
        review = graph.node("review_a")

        def with_reviewer(reviewer):
            return graph.model_copy(update={"nodes": tuple(
                author if node.id == author.id else reviewer if node.id == review.id else node
                for node in graph.nodes
            )})

        for effort in (None, "high", "max"):
            with self.subTest(effort=effort):
                reviewer = review.model_copy(update={"selection": ModelSelection(model="flash", effort=effort)})
                with self.assertRaises(HTTPException) as rejection:
                    self.graphs.validate(with_reviewer(reviewer), actor, authoring=True)
                self.assertEqual(rejection.exception.status_code, 422)
                self.assertIn("forced tool choice", rejection.exception.detail)

        with self.assertRaises(HTTPException) as rejection:
            self.graphs.validate(with_reviewer(review.model_copy(update={"fallback_model": "flash"})), actor)
        self.assertIn("forced tool choice", rejection.exception.detail)

        reviewer = review.model_copy(update={"selection": ModelSelection(model="flash", effort="none")})
        self.graphs.validate(with_reviewer(reviewer), actor, authoring=True)


class EvidenceToolChoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_declared_decider_must_record_the_decision_first(self):
        from dataclasses import make_dataclass
        from types import SimpleNamespace

        from pydantic_ai.messages import ToolReturnPart

        definition = evidence_graph()
        gate = next(node for node in definition.nodes if isinstance(node, EvidenceGateNode))
        decider = gate.deciders[0]

        class Graphs:
            async def definition_for(self, db, turn_id, invocation_id=None):
                return None, definition, None

        class Database:
            graphs = Graphs()

            async def authorize_scope(self, scope, db=None):
                return None

            def sessions(self):
                class Sessions:
                    async def __aenter__(self):
                        return object()

                    async def __aexit__(self, *exc):
                        return False

                return Sessions()

        capability = EvidenceGateCapability.__new__(EvidenceGateCapability)
        capability.database = Database()
        request = make_dataclass("Request", [("model_settings", dict)])
        deps = SimpleNamespace(
            graph=SimpleNamespace(node_id=decider, invocation_id=None),
            authority_id="a" * 64, turn_id="run",
        )
        ctx = SimpleNamespace(deps=deps, messages=[])
        result = await capability.before_model_request(ctx, request({"max_tokens": 16}))
        self.assertEqual(result.model_settings, {"max_tokens": 16, "tool_choice": [EVIDENCE_TOOL]})
        ctx.messages = [SimpleNamespace(parts=[
            ToolReturnPart(tool_name=EVIDENCE_TOOL, content={}, tool_call_id="decision"),
        ])]
        result = await capability.before_model_request(ctx, request({"max_tokens": 16}))
        self.assertEqual(result.model_settings, {"max_tokens": 16})
