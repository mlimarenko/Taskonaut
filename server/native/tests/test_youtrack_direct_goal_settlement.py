"""Direct source host-merge settlement through canonical saved records."""

import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from native.tests.asyncio_debug import configure_loop_debug
from native.tests.test_default_branch_push import PushTransport
from native.tests.test_reviewed_merge import HEAD, MERGE, TARGET_BRANCH, UPDATED, ReviewedDelivery
from pydantic import ValidationError
from sqlalchemy import select

from taskonaut.acceptance import Candidate, ReviewerIdentity
from taskonaut.acceptance_contracts import (
    DefaultBranchPushPolicy,
    DeliveryAcceptancePolicy,
    GitSubject,
    RuntimeRequirement,
)
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from taskonaut.acceptance_service import (
    PushReobservationRequest,
    ReviewOpinion,
    Submission,
    identity,
    push_reobservation_record_id,
)
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    GraphEntry,
    GraphParameter,
    InputBinding,
    LiteralBinding,
)
from taskonaut.agent_graph_instance import admitted_parameters
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphDraft, AgentGraphRun, AgentGraphVisit
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
    load_evidence,
)
from taskonaut.contracts import ExecutionContext, Grant, NewMessage, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import (
    Connection,
    Effect,
    Message,
    MessageSource,
    ProductTurnAuthority,
    Session,
    Turn,
    User,
    now,
)
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.product_identity import ProductGrant
from taskonaut.product_runs import ProductRunCreate, routes
from taskonaut.youtrack_claim import claim_fence
from taskonaut.youtrack_delivery import decision_linked_push_observation, delivery_decision

PROJECT = "0-1"
ISSUE = "9-9"
CLAIM_COMMENT = "7-10"


class DirectGoalSettlement(ReviewedDelivery):
    async def asyncSetUp(self):
        configure_loop_debug()
        await self.initialize_delivery()
        await self.enable_youtrack()

    async def enable_youtrack(self):
        policy = {
            "require_approval": False,
            "product": {
                "provider": "youtrack", "access": "account", "personal_owner": False,
                "account_scope": "full", "base_url": "https://youtrack.example.test",
                "claim": True, "write": True,
            },
        }
        self.database.settings.installation_id = "qa-taskonaut"
        self.database.settings.youtrack_claim_grant = "yt"
        self.youtrack_grant = Grant(
            id="yt", kind="youtrack", revision=1, credential="yt-sealed", read_only=False, policy=policy,
        )
        original_credentials = self.connections.credentials

        async def credentials(scope, grant, *, write=False):
            if grant.kind == "youtrack":
                await self.connections.check(scope, grant)
                return {
                    "base_url": "https://youtrack.example.test", "token": "yt-token",
                    "account_scope": "full", "write": True,
                }
            return await original_credentials(scope, grant, write=write)
        self.connections.credentials = credentials
        self.terms = self.terms.model_copy(update={
            "allowed_targets": (*self.terms.allowed_targets, "grant:yt"),
        })
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.grants.append(self.youtrack_grant)
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            db.add(Connection(
                id="yt", owner_id="owner", kind="youtrack", name="YouTrack",
                credential="yt-sealed", read_only=False, revision=1, policy=json.dumps(policy),
            ))
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            goal.connections = json.dumps([grant.id for grant in self.scope.grants])
            goal.grants_key = self.scope.grants_key
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())
            (await db.get(Turn, "turn")).connections = json.dumps([grant.id for grant in self.scope.grants])
            db.add(Message(
                session_id="session", turn_id="turn", author_id="owner", role="user",
                content=self.security.seal("ship"), identity="user:turn",
            ))
            await db.flush()
            db.add(MessageSource(
                message_identity="user:turn", kind="web", mirror=True,
                data=self.security.seal({"kind": "web", "sent_as_goal": True}),
            ))
        original = self.transport.pipeline

        def canonical_pipeline():
            return {**original(), "web_url": (
                f"https://gitlab.example/p/-/pipelines/{self.transport.observed_pipeline_id}"
            )}
        self.transport.pipeline = canonical_pipeline

    async def seed_claim(self, *, effect_id="claim-effect", turn="turn", comment=CLAIM_COMMENT,
                         issue=ISSUE, project=PROJECT, created_at="2026-12-15T10:00:00+00:00",
                         settled_at="2026-12-15T10:00:01+00:00", state="confirmed",
                         grant=None, tool_name=None):
        grant = grant or self.youtrack_grant
        value = {
            "issue_id": issue, "id_readable": "TSK-9", "project": {"id": project},
            "state": "In Progress", "session_id": self.scope.session_id,
            "comment_id": comment, "claim_turn_id": turn,
        }
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=grant.id,
            run_id=f"{turn}:visit:1", call_id="visit_1", input_id=turn,
        )
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin",
            phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                method="POST", path=f"/api/issues/{issue}/comments", payload={"text": "claim"},
                before={"State": "Open"}, desired={"State": "In Progress"},
                claimed_at="2026-12-15T09:59:59+00:00",
            ),
            acknowledgement={"comment_id": comment},
            observations=[ConnectorObservation(
                outcome="confirmed", basis="current_state", observed_at=settled_at,
            )],
            readbacks=[value], host_result={"value": value},
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=effect_id, session_id=self.scope.session_id, turn_id=turn, actor_id="owner",
                tool_name=tool_name or scoped_operation_name("youtrack", grant.id, "youtrack_issue_claim"),
                arguments=self.security.seal("{}"), fingerprint="f" * 64, state=state,
                resolution=self.security.seal(evidence.model_dump_json()),
                created_at=created_at, settled_at=settled_at if state == "confirmed" else None,
            ))

    async def add_settlement_turn(self):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.active_turn, session.status = "settle", "running"
            db.add(Turn(
                id="settle", session_id="session", actor_id="owner", model=self.settings.default_model,
                status="running", request_key="settle", request_fingerprint="settle",
                prompt=self.security.seal("settle"), workflow_id="settle", connections="[]",
            ))
            await db.flush()
            db.add(ProductTurnAuthority(turn_id="settle", actor_id="owner", authority_version="1"))
        self.settlement_scope = RunScope(
            "session", "settle", "owner", self.settings.default_model,
            [self.youtrack_grant], "private", "web",
        )
        self.settlement_scope.product_grant = ProductGrant("owner", "1")

    async def prepare_settlement_graph(self, submission_id):
        grant = self.youtrack_grant
        node = DeterministicNode(
            id="settle", label="Settle", operation="youtrack_issue_settle", grant_id=grant.id,
            inputs={
                "issue_id": LiteralBinding(value=ISSUE),
                "submission_id": LiteralBinding(value=submission_id),
                "project": LiteralBinding(value=PROJECT),
            },
            outputs=("state", "comment_id"), outcomes=("success",),
        )
        definition = AgentGraphDefinition(
            id="settle-graph", name="Settle graph", entry_node_id="settle", nodes=(node,),
            edges=(AgentEdge(
                id="settle-end", source_node_id="settle", on_outcome="success", target_node_id=None,
            ),),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "settle")
            turn.prompt = self.security.seal("settle")
            db.add(AgentGraphAdmission(
                turn_id="settle", root_turn_id="settle", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="settle", node_id="settle", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(
                turn_id="settle", ordinal=1, node_id="settle",
                started_at=datetime.now(UTC).isoformat(),
            ))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "settle")
        self.settlement_scope = replace(self.settlement_scope, graph=binding)
        return {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id}

    def settle_args(self, submission_id, **changes):
        return {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id, **changes}

    async def settle(self, submission_id, *, scope=None, args=None, grant=None):
        return await self.connections.execution._confirmed_tracker_issue(
            scope or self.settlement_scope, grant or self.youtrack_grant,
            args or self.settle_args(submission_id), action="youtrack_issue_settle",
        )

    async def accepted_direct(self, *, seed_claim=True):
        submission_id = await self.prepare_reviewed_delivery()
        if seed_claim:
            await self.seed_claim()
        self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            decision = await self.service.final(db, submission_id)
            assert decision is not None and decision.accepted, decision.gaps
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            self.assertEqual(dispatch.state, "accepted")
        await self.add_settlement_turn()
        return submission_id

    async def install_source_graph(
        self, *, api_target=None, include_settle=True, enabled=True,
        literal_issue=None, literal_project=None, tail_to_source=False, grant_id=None,
    ):
        source = AgentNode(
            id="source", label="Source", outcomes=("done",),
            selection=ModelSelection(model=self.settings.default_model),
        )
        condition = ConditionNode(
            id="condition", label="Route", predicate="True",
            outcomes=("true", "false", "missing", "error"),
        )
        edges = [AgentEdge(id="source-done", source_node_id="source", on_outcome="done", target_node_id="condition")]
        nodes = [source, condition]
        if include_settle:
            inputs = {
                "issue_id": LiteralBinding(value=literal_issue) if literal_issue is not None
                else InputBinding(key="issue_id"),
                "project": LiteralBinding(value=literal_project) if literal_project is not None
                else InputBinding(key="project"),
                "submission_id": InputBinding(key="submission_id"),
            }
            settle = DeterministicNode(
                id="settle", label="Settle", operation="youtrack_issue_settle",
                grant_id=grant_id or self.youtrack_grant.id, inputs=inputs,
                outputs=("state", "comment_id"), outcomes=("success",),
            )
            nodes.append(settle)
            edges.append(AgentEdge(
                id="settle-done", source_node_id="settle", on_outcome="success",
                target_node_id="source" if tail_to_source else None,
            ))
        for outcome in condition.outcomes:
            edges.append(AgentEdge(
                id=f"condition-{outcome}", source_node_id="condition", on_outcome=outcome,
                target_node_id="settle" if include_settle and outcome == "true" else None,
            ))
        entries = () if api_target is None else (GraphEntry(
            id="settlement", kind="api", target_node_id=api_target, enabled=enabled,
        ),)
        definition = AgentGraphDefinition(
            id="source-delivery", name="Source delivery", entry_node_id="source",
            entries=entries,
            parameters=(
                GraphParameter(key="issue_id", label="Issue", type="string", required=True),
                GraphParameter(key="project", label="Project", type="string", required=True),
                GraphParameter(key="submission_id", label="Submission", type="string", required=True),
            ),
            nodes=tuple(nodes), edges=tuple(edges),
        )
        graphs = self.database.graphs
        actor = await self.database.user("owner")
        draft = await graphs.save(definition, 0, actor)
        published = await graphs.publish(definition.id, draft.version, actor)
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "turn")
            row = await graphs.retained(db, published.graph)
            manifest = AgentGraphDefinition.model_validate_json(row.definition)
            await graphs.admit(
                db, root, row, manifest, grants=list(self.scope.grants),
                context=ExecutionContext("private", "web"), entry_node_id=manifest.entry_node_id,
            )
        return published.graph

    async def accepted_with_opt_in(self, *, seed_claim=True, **graph_options):
        await self.install_source_graph(**graph_options)
        submission_id = await self.prepare_reviewed_delivery()
        if seed_claim:
            await self.seed_claim()
        self.assertTrue(await self.service.advance(submission_id))
        return submission_id

    async def settlement_turns(self, submission_id):
        async with self.database.sessions() as db:
            return list(await db.scalars(select(Turn).where(
                Turn.session_id == "session",
                Turn.request_key == f"youtrack-settlement:{submission_id}",
            )))

    async def test_opt_in_admission_runs_real_writer_path(self):
        if not find_spec("agent_workspace"):
            self.skipTest("Requires the optional WorkClient")
        extra = replace(self.scope.grants[0], id="extra-grant")
        self.scope.grants.append(extra)
        self.scope.grants.sort(key=lambda grant: grant.id)
        self.terms = self.terms.model_copy(update={
            "allowed_targets": (*self.terms.allowed_targets, "grant:extra-grant"),
        })
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            db.add(Connection(
                id=extra.id, owner_id="owner", kind=extra.kind, name="Additional source",
                credential=extra.credential, read_only=extra.read_only,
                revision=extra.revision, policy=json.dumps(extra.policy),
            ))
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            goal.connections = json.dumps([grant.id for grant in self.scope.grants])
            goal.grants_key = self.scope.grants_key
            (await db.get(GoalTurn, "turn")).contract_snapshot = self.security.seal(self.snapshot.model_dump_json())
            (await db.get(Turn, "turn")).connections = goal.connections
        reference = await self.install_source_graph()
        async with self.database.sessions.begin() as db:
            await self.database.graphs.persist_selection(db, "session", reference, None, retained=True)
            dialog_before = await self.database.graphs.stored_entry(db, "session")
            session = await db.get(Session, "session")
            session.title, session.model = "New conversation", "selected-model"
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.assertTrue(await self.service.advance(submission_id))
        turns = await self.settlement_turns(submission_id)
        self.assertEqual(len(turns), 1)
        settlement = turns[0]
        self.assertEqual(settlement.status, "queued")
        self.assertEqual(json.loads(settlement.connections), [grant.id for grant in self.scope.grants])
        self.assertEqual(len(json.loads(settlement.connections)), 3)
        async with self.database.sessions() as db:
            self.assertEqual(await self.database.graphs.stored_entry(db, "session"), dialog_before)
            session = await db.get(Session, "session")
            self.assertEqual((session.title, session.model), ("New conversation", "selected-model"))
            messages = list(await db.scalars(select(Message).where(Message.turn_id == settlement.id)))
            self.assertEqual(messages, [])
            self.assertIsNone(await db.get(MessageSource, f"user:{settlement.id}"))
            admission = await db.get(AgentGraphAdmission, settlement.id)
            self.assertIsNotNone(admission)
            run = await db.get(AgentGraphRun, settlement.id)
            self.assertEqual(run.node_id, "settle")
            self.assertEqual(
                await admitted_parameters(self.database, db, settlement.id),
                {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id},
            )
        claimed = await self.database.claim_next()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, settlement.id)
        prepared = await self.database.prepare(settlement.id)
        self.assertIsInstance(prepared.graph_node, DeterministicNode)
        self.assertEqual(prepared.scope.graph.node_id, "settle")
        path = f"/api/issues/{ISSUE}"
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Session": "session", "Agent Host": "qa-taskonaut",
        }
        comments = [{
            "id": CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
            "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`",
        }]
        activities, transitions = [], []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    comment_id = url.rsplit("/", 1)[-1]
                    return next(row for row in comments if row["id"] == comment_id)
                self.assertEqual(url, path)
                return {
                    "id": ISSUE, "idReadable": "TSK-9", "project": {"id": PROJECT},
                    "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                    "customFields": [
                        {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                        for name, value in state.items()
                    ],
                }
            self.assertEqual(method, "POST")
            timestamp = 10 + len(activities)
            event = {"id": f"9-{timestamp}", "timestamp": timestamp}
            if url == path + "/comments":
                row = {
                    "id": f"7-{timestamp}", "created": timestamp, "updated": None,
                    "deleted": False, "text": body["text"],
                }
                comments.append(row)
                activities.append({
                    **event, "$type": "CommentActivityItem", "added": [row],
                    "target": {"id": row["id"]}, "removed": [],
                })
                return row
            if url == path:
                state.update({field["name"]: field["value"] for field in body["customFields"]})
                return None
            self.assertEqual(url, "/api/commands")
            self.assertEqual(body["issues"], [{"id": ISSUE}])
            destination = body["query"].removeprefix("State: ")
            transitions.append(destination)
            state["State"] = {"name": destination}
            activities.append({**event, "field": {"id": "State"}, "added": [state["State"]]})
            return None

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.connections)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
        ):
            result = await self.database.graphs.execute_deterministic(
                prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id,
            )
        self.assertEqual(transitions, ["Review", "Done"])
        self.assertEqual((result.data["state"], result.data["session_id"]), ("Done", "reviewer"))
        self.assertEqual((result.data["sha"], result.data["issue_id"]), ("a" * 40, ISSUE))

    async def test_consumed_claim_does_not_admit_settlement_turn(self):
        await self.install_source_graph()
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        target, digest = claim_fence(self.youtrack_grant.id, ISSUE, CLAIM_COMMENT)
        reservation = await self.database.target_claims.reserve_once(
            self.scope, target=target, effect="write", intent="youtrack_issue_stop", digest=digest,
        )
        self.assertEqual(reservation.status, "reserved")
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(await self.settlement_turns(submission_id), [])
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Goal, "session")).status, "complete")

    async def test_no_opt_in_does_not_admit_settlement_turn(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_api_entry_for_other_target_does_not_admit_settlement_turn(self):
        submission_id = await self.accepted_with_opt_in(
            api_target="source", include_settle=False,
        )
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_settlement_tail_into_model_does_not_admit(self):
        submission_id = await self.accepted_with_opt_in(tail_to_source=True)
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_literal_claim_mismatch_does_not_admit(self):
        submission_id = await self.accepted_with_opt_in(literal_issue="9-8")
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_missing_claim_does_not_admit(self):
        submission_id = await self.accepted_with_opt_in(seed_claim=False)
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_unpublished_settlement_graph_does_not_admit(self):
        await self.install_source_graph()
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        async with self.database.sessions() as db:
            version = (await db.get(AgentGraphDraft, "source-delivery")).version
        actor = await self.database.user("owner")
        await self.database.graphs.unpublish("source-delivery", version, actor)
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_shared_session_does_not_admit(self):
        await self.install_source_graph()
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(await self.settlement_turns(submission_id), [])

    async def test_replay_keeps_one_admitted_settlement_turn(self):
        submission_id = await self.accepted_with_opt_in()
        turn = (await self.settlement_turns(submission_id))[0]
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "completed"
            db.add(Message(session_id="session", turn_id=turn.id, role="assistant", author_id=None,
                           content=self.security.seal("saved output"), identity=f"output:{turn.id}"))
        with patch.object(self.database, "submit", wraps=self.database.submit) as submit:
            self.assertTrue(await self.service.advance(submission_id))
            self.assertEqual(submit.await_count, 1)
        self.assertEqual(len(await self.settlement_turns(submission_id)), 1)
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            message = await db.scalar(select(Message).where(Message.identity == f"output:{turn.id}"))
            self.assertIsNotNone(message)
            self.assertEqual(self.security.unseal(message.content), b"saved output")

    async def test_ordinary_api_entry_and_dialog_selection_are_unchanged(self):
        reference = await self.install_source_graph()
        async with self.database.sessions.begin() as db:
            actor = await self.database.goals.saved_actor(db, await db.get(Goal, "session"))
            await self.database.graphs.persist_selection(db, "session", reference, None, retained=True)
            before = await self.database.graphs.stored_entry(db, "session")
        router = routes(SimpleNamespace(database=self.database), lambda: actor)
        endpoint = next(route.endpoint for route in router.routes if route.path == "/api/product/runs"
                        and "POST" in route.methods)
        receipt = await endpoint(ProductRunCreate(
            session_id="session",
            prompt="ordinary api request", request_key="ordinary-api",
            graph=reference, connections=[grant.id for grant in self.scope.grants],
            parameters={"issue_id": ISSUE, "project": PROJECT, "submission_id": "api"},
        ), Request({"type": "http", "method": "POST", "path": "/api/product/runs", "headers": []}), actor)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, receipt.turn_id)).node_id, "source")
            self.assertEqual(await self.database.graphs.stored_entry(db, "session"), before)
            self.assertIsNotNone(await db.scalar(select(Message).where(
                Message.turn_id == receipt.turn_id, Message.role == "user",
            )))

    async def test_admission_failure_does_not_retry_confirmed_merge(self):
        await self.install_source_graph()
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        original = self.database.submit
        failed = {"done": False}

        async def submit(actor, session_id, body, **kwargs):
            if (isinstance(body, NewMessage)
                    and body.request_key.startswith("youtrack-settlement:")
                    and not failed["done"]):
                failed["done"] = True
                session = await kwargs["db"].get(Session, session_id)
                session.title = "must roll back"
                await kwargs["db"].flush()
                raise HTTPException(409, "synthetic admission refusal")
            return await original(actor, session_id, body, **kwargs)
        self.database.submit = submit
        try:
            self.assertTrue(await self.service.advance(submission_id))
        finally:
            self.database.submit = original
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(AcceptanceDispatch, submission_id)).state, "accepted")
            self.assertEqual((await db.get(Goal, "session")).status, "complete")
            self.assertNotEqual((await db.get(Session, "session")).title, "must roll back")
        self.assertEqual(await self.settlement_turns(submission_id), [])
        self.assertTrue(await self.service.advance(submission_id))
        self.assertEqual(self.transport.merge_calls, 1)
        self.assertEqual(len(await self.settlement_turns(submission_id)), 1)

    async def test_confirmed_direct_host_merge_goal_settles(self):
        submission_id = await self.accepted_direct()
        result = await self.settle(submission_id)
        decision = result["decision"]
        self.assertTrue(decision.direct_goal)
        self.assertTrue(decision.accepted)
        self.assertEqual(result["issue_id"], ISSUE)
        self.assertEqual(result["comment_id"], CLAIM_COMMENT)
        self.assertEqual((decision.root_turn_id, decision.claim_turn_id), ("turn", "turn"))
        self.assertEqual(decision.reviewer_session_id, "reviewer")
        self.assertEqual(decision.sha, "a" * 40)
        self.assertEqual(decision.pipeline_url, "https://gitlab.example/p/-/pipelines/11")

    async def test_missing_pipeline_without_opt_in_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions() as db:
            row = await db.get(AcceptanceSubmission, submission_id)
        original_get = self.service.objects.get

        async def tampered(object_id):
            raw = await original_get(object_id)
            if object_id == row.object_id:
                value = json.loads(raw)
                value["candidate"]["subject"]["pipeline_id"] = None
                return json.dumps(value, sort_keys=True).encode()
            return raw

        with (
            patch.object(self.service.objects, "get", new=tampered),
            self.assertRaisesRegex(
                PermissionError, "missing merge request pipeline requires default-branch push delivery",
            ),
        ):
            await self.settle(submission_id)

    async def test_blocked_review_is_ineligible(self):
        submission_id = await self.submit()
        reviewer = await self.open_review(submission_id)
        await self.finish_review(reviewer, ReviewOpinion(outcome="changes_requested", reason="Fix it."))
        await self.seed_claim()
        self.assertTrue(await self.service.advance(submission_id))
        await self.add_settlement_turn()
        with self.assertRaisesRegex(PermissionError, "goal is not complete"):
            await self.settle(submission_id)

    async def test_unresolved_effect_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="unresolved", session_id="session", turn_id="turn", actor_id="owner",
                tool_name="gitlab_create_commit", arguments=self.security.seal("{}"),
                fingerprint="u" * 64, state="failed", created_at=now(), settled_at=now(),
            ))
        with self.assertRaisesRegex(PermissionError, "unresolved action"):
            await self.settle(submission_id)

    async def seed_pending_settlement(
        self, submission_id, *, phase="reserved", call_id="visit_1", run_id="settle:visit:1",
        input_id="settle", payload=None, before=None,
    ):
        binding = ConnectorBinding(
            scope=self.settlement_scope, operation="youtrack_issue_settle",
            grant_id=self.youtrack_grant.id, run_id=run_id, call_id=call_id, input_id=input_id,
        )
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase=phase,
            dispatch=ConnectorDispatch(
                method="POST", path="/api/commands",
                payload=payload or {"query": "State: Review", "issues": [{"id": ISSUE}], "silent": True},
                before=before or {"issue_id": ISSUE, "project_id": PROJECT},
                desired={
                    "Agent": "taskonaut", "Agent Session": "reviewer",
                    "Agent Host": "qa-taskonaut", "State": "Done",
                },
                claimed_at="2026-12-15T12:00:00+00:00",
            ) if phase == "dispatch_claimed" else None,
        )
        tool_name = scoped_operation_name("youtrack", self.youtrack_grant.id, "youtrack_issue_settle")
        arguments = json.dumps(
            {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id},
            sort_keys=True, default=str,
        )
        fingerprint = hashlib.sha256(f"{tool_name}:{arguments}".encode()).hexdigest()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=binding.effect_id(), session_id="session", turn_id="settle", actor_id="owner",
                tool_name=tool_name, arguments=self.security.seal(arguments), fingerprint=fingerprint,
                state="pending", resolution=self.security.seal(evidence.model_dump_json()),
                created_at=now(), settled_at=None,
            ))

    async def test_current_reserved_settlement_effect_is_allowed(self):
        submission_id = await self.accepted_direct()
        await self.prepare_settlement_graph(submission_id)
        await self.seed_pending_settlement(submission_id)
        result = await self.settle(submission_id)
        self.assertEqual(result["comment_id"], CLAIM_COMMENT)

    async def test_abandoned_pending_settlement_effect_is_ineligible(self):
        submission_id = await self.accepted_direct()
        await self.prepare_settlement_graph(submission_id)
        await self.seed_pending_settlement(
            submission_id, call_id="visit_2", run_id="settle:visit:2",
        )
        with self.assertRaisesRegex(PermissionError, "unresolved action"):
            await self.settle(submission_id)

    async def test_ambiguous_dispatch_claimed_effect_is_ineligible(self):
        submission_id = await self.accepted_direct()
        await self.prepare_settlement_graph(submission_id)
        await self.seed_pending_settlement(
            submission_id, phase="dispatch_claimed",
            payload={"query": "State: Done", "issues": [{"id": ISSUE}], "silent": True},
        )
        with self.assertRaisesRegex(PermissionError, "unresolved action"):
            await self.settle(submission_id)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_full_writer_reauthorizes_both_settlement_transitions(self):
        await self.exercise_full_writer(review_only=False)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_sealed_review_stage_finishes_once_without_done(self):
        await self.exercise_full_writer(review_only=True)

    async def exercise_full_writer(self, *, review_only):
        if review_only:
            policy = self.policy.model_dump(mode="json")
            policy["tracker_completion_stage"] = "review"
            self.policy = DeliveryAcceptancePolicy.model_validate(policy)
            self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
            self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
            self.scope.goal_contract = self.snapshot
            async with self.database.sessions.begin() as db:
                (await db.get(Goal, "session")).contract_terms = self.security.seal(self.terms.model_dump_json())
                (await db.get(GoalTurn, "turn")).contract_snapshot = self.security.seal(self.snapshot.model_dump_json())
        submission_id = await self.accepted_direct()
        args = await self.prepare_settlement_graph(submission_id)
        scope, grant = self.settlement_scope, self.youtrack_grant
        resolved = (await self.settle(submission_id))["decision"]
        self.assertEqual(resolved.tracker_completion_stage, "review" if review_only else None)
        self.assertTrue(resolved.direct_goal and resolved.accepted)
        path = f"/api/issues/{ISSUE}"
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Session": "session", "Agent Host": "qa-taskonaut",
        }
        comments = [{
            "id": CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
            "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`",
        }]
        activities, transitions = [], []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    comment_id = url.rsplit("/", 1)[-1]
                    return next(row for row in comments if row["id"] == comment_id)
                self.assertEqual(url, path)
                return {
                    "id": ISSUE, "idReadable": "TSK-9", "project": {"id": PROJECT},
                    "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                    "customFields": [
                        {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                        for name, value in state.items()
                    ],
                }
            self.assertEqual(method, "POST")
            timestamp = 10 + len(activities)
            event = {"id": f"9-{timestamp}", "timestamp": timestamp}
            if url == path + "/comments":
                row = {
                    "id": f"7-{timestamp}", "created": timestamp, "updated": None,
                    "deleted": False, "text": body["text"],
                }
                comments.append(row)
                activities.append({
                    **event, "$type": "CommentActivityItem", "added": [row],
                    "target": {"id": row["id"]}, "removed": [],
                })
                return row
            if url == path:
                state.update({field["name"]: field["value"] for field in body["customFields"]})
                return None
            self.assertEqual(url, "/api/commands")
            self.assertEqual(body["issues"], [{"id": ISSUE}])
            destination = body["query"].removeprefix("State: ")
            transitions.append(destination)
            state["State"] = {"name": destination}
            activities.append({**event, "field": {"id": "State"}, "added": [state["State"]]})
            return None

        original = self.connections.execution._confirmed_tracker_issue
        phases = []

        async def spy(scope_arg, grant_arg, args_arg, *, action):
            if scope_arg.turn_id == "settle":
                async with self.database.sessions() as db:
                    row = await db.scalar(select(Effect).where(
                        Effect.session_id == "session", Effect.turn_id == "settle",
                        Effect.state == "pending",
                    ))
                    phase = None if row is None else load_evidence(self.database, row).phase
                phases.append((tuple(transitions), phase))
            return await original(scope_arg, grant_arg, args_arg, action=action)

        host = HostInvocation(
            scope.root_run_id, f"visit_{scope.graph.visit}", scope.turn_id,
            scoped_operation_name("youtrack", grant.id, "youtrack_issue_settle"), args,
        )
        self.connections.execution._confirmed_tracker_issue = spy
        from agent_workspace.youtrack.work import WorkClient

        finish_calls = []
        finish = WorkClient.finish

        def counted_finish(client, *args, **kwargs):
            finish_calls.append(args[0])
            return finish(client, *args, **kwargs)

        with (patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
              patch.object(WorkClient, "finish", counted_finish)):
            result = await self.connections.execution.tool(
                scope, grant, "youtrack_issue_settle", args, host_invocation=host,
            )
            if review_only:
                repeated = await self.connections.execution.tool(
                    scope, grant, "youtrack_issue_settle", args, host_invocation=host,
                )
                self.assertEqual(repeated, result)
                target, digest = claim_fence(grant.id, ISSUE, CLAIM_COMMENT)
                later = await self.database.target_claims.reserve_once(
                    replace(scope, turn_id="later"), target=target, effect="write",
                    intent="youtrack_issue_settle", digest=digest,
                )
                self.assertEqual(later.status, "already_reserved")
        self.assertEqual(finish_calls, [ISSUE])
        self.assertEqual(transitions, ["Review"] if review_only else ["Review", "Done"])
        self.assertEqual((result["state"], result["session_id"]),
                         ("Review", "session") if review_only else ("Done", "reviewer"))
        self.assertEqual((result["sha"], result["issue_id"]), ("a" * 40, ISSUE))
        self.assertIn(((), "reserved"), phases)
        self.assertIn(((), "dispatch_claimed"), phases)
        if not review_only:
            self.assertIn((("Review",), "dispatch_claimed"), phases)
        else:
            self.assertEqual(len(comments), 2)
            self.assertEqual(result["comment_id"], comments[1]["id"])
            self.assertEqual(result["submission_comment_id"], comments[1]["id"])
            self.assertTrue(comments[1]["text"].startswith("## Сделано"))
            self.assertIn(resolved.sha, comments[1]["text"])
            self.assertIn(resolved.mr_url, comments[1]["text"])
            self.assertIn("проверка целевого поведения ещё требуется", comments[1]["text"])
            self.assertIn("Live target behavior", result["remaining_verification"])
        async with self.database.sessions() as db:
            row = await db.scalar(select(Effect).where(
                Effect.session_id == "session", Effect.turn_id == "settle",
                Effect.state == "confirmed",
            ))
            self.assertIsNotNone(row)
            evidence = load_evidence(self.database, row)
            self.assertEqual(evidence.observations[-1].outcome, "confirmed")
            self.assertEqual(evidence.dispatch.payload["query"], "State: Review")
            self.assertEqual(evidence.host_result["value"], result)
            self.assertEqual(evidence.acknowledgement, {"comment_id": result["comment_id"]})

    async def test_changed_actor_version_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            (await db.get(User, "owner")).auth_version += 1
        with self.assertRaisesRegex(PermissionError, "complete for its current owner"):
            await self.settle(submission_id)

    async def test_different_user_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            db.add(User(id="other", username="other", display_name="Other", password="unused", role="admin"))
        with self.assertRaises(PermissionError):
            await self.settle(submission_id, scope=replace(self.settlement_scope, actor_id="other"))

    async def test_shared_session_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        with self.assertRaisesRegex(PermissionError, "private web delivery session"):
            await self.settle(submission_id)

    async def test_unrelated_issue_is_ineligible(self):
        submission_id = await self.accepted_direct()
        with self.assertRaisesRegex(PermissionError, "not confirmed for this issue"):
            await self.settle(submission_id, args=self.settle_args(submission_id, issue_id="9-8"))

    async def test_missing_claim_is_ineligible(self):
        submission_id = await self.accepted_direct(seed_claim=False)
        with self.assertRaisesRegex(PermissionError, "one unambiguous original same-turn"):
            await self.settle(submission_id)

    async def test_ambiguous_same_turn_claim_is_ineligible(self):
        submission_id = await self.accepted_direct()
        await self.seed_claim(effect_id="claim-effect-2", comment="7-11")
        with self.assertRaisesRegex(PermissionError, "one unambiguous original same-turn"):
            await self.settle(submission_id)

    async def test_stale_claim_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="later", session_id="session", actor_id="owner", model=self.settings.default_model,
                status="completed", request_key="later", request_fingerprint="later",
                prompt=self.security.seal("later"), workflow_id="later", connections="[]",
            ))
        await self.seed_claim(
            effect_id="claim-later", turn="later", created_at="2026-12-15T11:00:00+00:00",
            settled_at="2026-12-15T11:00:01+00:00",
        )
        with self.assertRaisesRegex(PermissionError, "later claim superseded"):
            await self.settle(submission_id)

    async def test_missing_owner_web_provenance_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            source = await db.get(MessageSource, "user:turn")
            source.kind = "slack"
        with self.assertRaisesRegex(PermissionError, "owner-authored web input"):
            await self.settle(submission_id)

    async def test_runtime_task_is_ineligible(self):
        policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch="develop",
            pipeline_source="merge_request_event", expected_target_protected=True,
        )
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=("grant:grant",), allowed_effects=("read", "write", "publish"),
            deadline=datetime.now(UTC) + timedelta(minutes=10), acceptance_phase="runtime",
            acceptance_policy=policy,
            runtime_requirement=RuntimeRequirement(target="target", artifact_id="artifact", source_sha="a" * 40),
        )
        snapshot = GoalContractSnapshot(
            generation=1, session_id="session", objective="Ship the change", terms=terms,
        )
        scope = RunScope(
            "session", "turn", "owner", self.settings.default_model,
            [self.youtrack_grant], "private", "web",
        )
        scope.goal_generation = 1
        scope.goal_contract = snapshot
        candidate = Candidate(
            session_id="session", generation=1, phase="runtime",
            subject=GitSubject(origin="https://gitlab.example", project_id="1", sha="a" * 40),
        )
        envelope = Submission(
            candidate=candidate, scope=scope, input_id="turn", run_id="turn", call_id="call",
            report_object="report", evidence_objects=(),
            implementers=(ReviewerIdentity(principal_id="agent:session", session_id="session"),),
        )
        submission_id = "c" * 64
        object_id = await self.service.objects.put(envelope.model_dump_json().encode())
        async with self.database.sessions.begin() as db:
            db.add(AcceptanceSubmission(
                id=submission_id, session_id="session", turn_id="turn", input_id="turn",
                generation=1, object_id=object_id,
            ))
        with self.assertRaisesRegex(PermissionError, "ordinary owner-authored source host-merge"):
            await delivery_decision(
                self.database, scope, submission_id,
                grant=self.youtrack_grant, issue_id=ISSUE, project=PROJECT,
            )

    async def test_changed_account_grant_is_ineligible(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "yt")
            connection.revision += 1
        with self.assertRaisesRegex(PermissionError, "grants are no longer current"):
            await self.settle(submission_id)

    async def test_pipeline_and_merge_request_project_mismatch_is_ineligible(self):
        original = self.transport.pipeline

        def foreign_pipeline():
            return {
                **original(), "web_url": (
                    f"https://gitlab.example/other/-/pipelines/{self.transport.observed_pipeline_id}"
                ),
            }
        self.transport.pipeline = foreign_pipeline
        submission_id = await self.accepted_direct()
        with self.assertRaisesRegex(PermissionError, "pipeline and merge request belong to different projects"):
            await self.settle(submission_id)



class DirectPushTransport(PushTransport):
    def __init__(self):
        super().__init__()
        self.push_status = "success"
        self.incomplete = False
        self.job_rows = [{
            "id": 4, "name": "build", "stage": "test", "status": "success",
            "allow_failure": False, "started_at": UPDATED, "finished_at": UPDATED,
            "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH},
        }]
        self.bridge_rows = [{
            "id": 5, "name": "deploy", "stage": "deploy", "status": "success",
            "allow_failure": False, "started_at": UPDATED, "finished_at": UPDATED,
            "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH},
            "downstream_pipeline": {
                "id": 31, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH, "status": "success",
            },
        }]

    def merge_request(self):
        return {**super().merge_request(), "diff_refs": {"base_sha": MERGE, "head_sha": HEAD}}

    async def request(self, method, path, *, params=None, json=None, raw=False, max_bytes=0, credentials=None):
        from urllib.parse import unquote
        decoded = unquote(path)
        if method == "GET" and decoded.startswith("/projects/1/pipelines"):
            pipeline = {
                "id": 23, "project_id": 1, "sha": self.push_sha, "ref": TARGET_BRANCH,
                "source": "push", "status": self.push_status,
                "web_url": "https://gitlab.example/p/-/pipelines/23", "updated_at": UPDATED,
            }
            if decoded == "/projects/1/pipelines":
                return ([] if self.push_status == "missing" else [pipeline]), ""
            if decoded == "/projects/1/pipelines/23":
                return pipeline, ""
            if decoded == "/projects/1/pipelines/23/jobs":
                return ([], None) if self.incomplete else (list(self.job_rows), "")
            if decoded == "/projects/1/pipelines/23/trigger_jobs":
                return list(self.bridge_rows), ""
        return await super().request(
            method, path, params=params, json=json, raw=raw, max_bytes=max_bytes, credentials=credentials,
        )


class DirectPushGoalSettlement(ReviewedDelivery):
    enable_youtrack = DirectGoalSettlement.enable_youtrack
    seed_claim = DirectGoalSettlement.seed_claim
    add_settlement_turn = DirectGoalSettlement.add_settlement_turn
    prepare_settlement_graph = DirectGoalSettlement.prepare_settlement_graph
    settle_args = DirectGoalSettlement.settle_args
    settle = DirectGoalSettlement.settle
    accepted_direct = DirectGoalSettlement.accepted_direct
    install_source_graph = DirectGoalSettlement.install_source_graph
    settlement_turns = DirectGoalSettlement.settlement_turns

    async def asyncSetUp(self):
        configure_loop_debug()
        await self.initialize_delivery()
        self.transport = DirectPushTransport()
        self.connections.gitlab = self.transport
        self.connections.connectors.gitlab.transport = self.transport
        self.policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="1", target_branch=TARGET_BRANCH,
            default_branch_push=DefaultBranchPushPolicy(
                target_branch=TARGET_BRANCH, base_sha=MERGE, ci_config_path=".gitlab-ci.yml",
                ci_config_digest=hashlib.sha256(b"config").hexdigest(),
            ),
        )
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        await self.enable_youtrack()

    async def provider_record(self, submission_id):
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id,
                AcceptanceRecord.kind == "provider",
            )))
        self.assertEqual(len(rows), 1)
        return rows[0]

    async def expire_goal_deadline(self):
        expired = datetime.now(UTC) - timedelta(minutes=1)
        self.terms = self.terms.model_copy(update={"deadline": expired})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    def accurate_push_inventory(self):
        self.transport.push_status = "running"
        self.transport.incomplete = False
        pipeline = {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH}
        self.transport.job_rows = [
            {"id": 4, "name": "build:required", "stage": "test", "status": "success",
             "allow_failure": False, "started_at": UPDATED, "finished_at": UPDATED,
             "pipeline": dict(pipeline)},
            {"id": 5, "name": "test:running", "stage": "test", "status": "running",
             "allow_failure": False, "started_at": UPDATED, "finished_at": None,
             "pipeline": dict(pipeline)},
            {"id": 6, "name": "quality:inspect", "stage": "test", "status": "failed",
             "allow_failure": True, "started_at": UPDATED, "finished_at": UPDATED,
             "pipeline": dict(pipeline)},
            {"id": 7, "name": "publish:package", "stage": "release", "status": "created",
             "allow_failure": True, "started_at": None, "finished_at": None,
             "pipeline": dict(pipeline)},
        ]
        self.transport.bridge_rows = [
            {"id": 8, "name": "deploy:preview", "stage": "deploy", "status": "pending",
             "allow_failure": False, "started_at": UPDATED, "finished_at": None,
             "pipeline": dict(pipeline), "downstream_pipeline": None},
        ]

    async def blocked_push(self, *, install_graph=False):
        self.accurate_push_inventory()
        await self.expire_goal_deadline()
        if install_graph:
            await self.install_source_graph()
        with patch.object(self.database.goals, "check_deadline", return_value=None):
            submission_id = await self.prepare_reviewed_delivery()
            await self.seed_claim()
            self.assertTrue(await self.service.advance(submission_id))
        return submission_id

    def reobservation_request(self, submission_id):
        return PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23,
            diagnostic_jobs=("quality:inspect",),
            deferred_publication_jobs=("publish:package",), consent=True,
        )

    def complete_push_observation(self):
        self.transport.push_status = "success"
        for row in self.transport.job_rows:
            if row["name"] == "test:running":
                row.update(status="success", finished_at=UPDATED)
            elif row["name"] == "publish:package":
                row["status"] = "manual"
        for row in self.transport.bridge_rows:
            if row["name"] == "deploy:preview":
                row.update(status="success", finished_at=UPDATED)

    async def reobserve_blocked(self, submission_id, request):
        self.complete_push_observation()
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        return owner, await self.service.reobserve_push(owner, "session", request)

    async def prepared_settlement_scope(self, submission_id):
        turns = await self.settlement_turns(submission_id)
        self.assertEqual(len(turns), 1)
        claimed = await self.database.claim_next()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, turns[0].id)
        return turns[0], await self.database.prepare(turns[0].id)

    def youtrack_request(self):
        path = f"/api/issues/{ISSUE}"
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Session": "session", "Agent Host": "qa-taskonaut",
        }
        comments = [{
            "id": CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
            "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`",
        }]
        activities, transitions = [], []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    comment_id = url.rsplit("/", 1)[-1]
                    return next(row for row in comments if row["id"] == comment_id)
                self.assertEqual(url, path)
                return {
                    "id": ISSUE, "idReadable": "TSK-9", "project": {"id": PROJECT},
                    "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                    "customFields": [
                        {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                        for name, value in state.items()
                    ],
                }
            self.assertEqual(method, "POST")
            timestamp = 10 + len(activities)
            event = {"id": f"9-{timestamp}", "timestamp": timestamp}
            if url == path + "/comments":
                row = {
                    "id": f"7-{timestamp}", "created": timestamp, "updated": None,
                    "deleted": False, "text": body["text"],
                }
                comments.append(row)
                activities.append({
                    **event, "$type": "CommentActivityItem", "added": [row],
                    "target": {"id": row["id"]}, "removed": [],
                })
                return row
            if url == path:
                state.update({field["name"]: field["value"] for field in body["customFields"]})
                return None
            self.assertEqual(url, "/api/commands")
            self.assertEqual(body["issues"], [{"id": ISSUE}])
            destination = body["query"].removeprefix("State: ")
            transitions.append(destination)
            state["State"] = {"name": destination}
            activities.append({**event, "field": {"id": "State"}, "added": [state["State"]]})
            return None
        return request, state, comments, transitions

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_reobserved_blocked_push_settles_review_only_once(self):
        submission_id = await self.blocked_push(install_graph=True)
        self.assertEqual(await self.settlement_turns(submission_id), [])
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            before = await self.service.final(db, submission_id)
            self.assertEqual(goal.status, "blocked")
            self.assertFalse(before.accepted)
            self.assertEqual(before.outcome, "failed")
            self.assertEqual(
                {item.state for item in before.required_checks},
                {"running", "pending", "failed", "success"},
            )
            contract = self.database.goals.contract(goal)
            self.assertIsNotNone(contract)
            self.assertLess(contract.terms.deadline, datetime.now(UTC))
            merge_row = await db.get(
                AcceptanceRecord, identity(submission_id, "merge", "receipt"),
            )
            review_row = await db.get(
                AcceptanceRecord, identity(submission_id, "review", "reviewer"),
            )
            self.assertIn(merge_row.id, before.receipt_references)
            self.assertIn(review_row.id, before.receipt_references)
            provider_row = await db.scalar(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id,
                AcceptanceRecord.kind == "provider",
            ))
            original = json.loads(await self.service.objects.get(provider_row.object_id))["observation"]
            self.assertEqual(original["pipeline"]["status"], "running")
            self.assertEqual(
                {job["name"]: job["status"] for job in original["jobs"]},
                {
                    "build:required": "success",
                    "test:running": "running",
                    "quality:inspect": "failed",
                    "publish:package": "created",
                },
            )
            self.assertEqual(
                [(job["name"], job["status"]) for job in original["trigger_jobs"]],
                [("deploy:preview", "pending")],
            )
        request = self.reobservation_request(submission_id)
        _owner, receipt = await self.reobserve_blocked(submission_id, request)
        self.assertEqual(receipt.submission_id, submission_id)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Goal, "session")).status, "blocked")
            self.assertEqual(await self.service.final(db, submission_id), before)
            success_row = await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
            )
            saved = json.loads(await self.service.objects.get(success_row.object_id))
            fresh_jobs = {job["name"]: job for job in saved["observation"]["jobs"]}
            self.assertEqual(saved["observation"]["pipeline"]["status"], "success")
            self.assertEqual(fresh_jobs["quality:inspect"]["status"], "failed")
            self.assertEqual(
                {key: fresh_jobs["publish:package"][key] for key in (
                    "id", "name", "stage", "allow_failure", "status", "started_at", "finished_at",
                )},
                {"id": 7, "name": "publish:package", "stage": "release", "allow_failure": True,
                 "status": "manual", "started_at": None, "finished_at": None},
            )
        turns = await self.settlement_turns(submission_id)
        self.assertEqual(len(turns), 1)
        settlement = turns[0]
        self.assertEqual(settlement.request_key, f"youtrack-settlement:{submission_id}")
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(Message).where(Message.turn_id == settlement.id)))
            self.assertIsNone(await db.get(MessageSource, f"user:{settlement.id}"))
            self.assertEqual(
                await admitted_parameters(self.database, db, settlement.id),
                {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id},
            )
        with self.assertRaisesRegex(PermissionError, "already used"):
            await self.reobserve_blocked(submission_id, request)
        self.assertEqual(len(await self.settlement_turns(submission_id)), 1)
        settlement, prepared = await self.prepared_settlement_scope(submission_id)
        request_handler, state, comments, transitions = self.youtrack_request()
        from agent_workspace.youtrack.work import WorkClient

        finish_calls, forbidden = [], []
        finish = WorkClient.finish

        def counted_finish(client, *args, **kwargs):
            finish_calls.append(args[0])
            return finish(client, *args, **kwargs)

        def forbidden_call(name):
            def call(*args, **kwargs):
                forbidden.append(name)
                raise AssertionError(f"WorkClient.{name} must not run for reobserved settlement.")
            return call

        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.connections)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request_handler),
            patch.object(WorkClient, "finish", counted_finish),
            patch.object(WorkClient, "verify", forbidden_call("verify")),
            patch.object(WorkClient, "return_to_open", forbidden_call("return_to_open")),
        ):
            result = await self.database.graphs.execute_deterministic(
                prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id,
            )
            replay = await self.connections.execution.tool(
                prepared.scope, self.youtrack_grant, "youtrack_issue_settle",
                self.settle_args(submission_id),
                host_invocation=HostInvocation(
                    prepared.scope.root_run_id, f"visit_{prepared.scope.graph.visit}",
                    prepared.scope.turn_id,
                    scoped_operation_name("youtrack", self.youtrack_grant.id, "youtrack_issue_settle"),
                    self.settle_args(submission_id),
                ),
            )
        self.assertEqual(replay, result.data)
        self.assertEqual(finish_calls, [ISSUE])
        self.assertEqual(forbidden, [])
        self.assertEqual(transitions, ["Review"])
        self.assertEqual(state["State"], {"name": "Review"})
        self.assertEqual(len(comments), 2)
        self.assertTrue(comments[1]["text"].startswith("## Сделано"))
        self.assertEqual(result.data["comment_id"], comments[1]["id"])
        self.assertEqual((result.data["sha"], result.data["issue_id"]), (HEAD, ISSUE))
        self.assertEqual(self.transport.merge_calls, 1)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Goal, "session")).status, "blocked")
            self.assertEqual(await self.service.final(db, submission_id), before)
            goal = await db.get(Goal, "session")
        from taskonaut.youtrack_settlement_trigger import admit_direct_youtrack_settlement

        async with self.database.sessions.begin() as db:
            self.assertIsNone(await admit_direct_youtrack_settlement(
                self.database, db, goal, submission_id,
            ))
        self.assertEqual(len(await self.settlement_turns(submission_id)), 1)
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_ordinary_blocked_push_is_not_admissible(self):
        from taskonaut.youtrack_settlement_trigger import admit_direct_youtrack_settlement

        submission_id = await self.blocked_push(install_graph=True)
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            owner = await db.get(User, "owner")
            self.assertIsNone(await admit_direct_youtrack_settlement(
                self.database, db, goal, submission_id, actor=owner,
            ))
        self.assertEqual(await self.settlement_turns(submission_id), [])
        await self.add_settlement_turn()
        with self.assertRaisesRegex(PermissionError, "goal is not complete"):
            await self.settle(submission_id)
        self.assertEqual(self.transport.merge_calls, 1)

    async def dispatch_decision(self, prepared, submission_id):
        return await delivery_decision(
            self.database, prepared.scope, submission_id, grant=self.youtrack_grant,
            issue_id=ISSUE, project=PROJECT, arguments=self.settle_args(submission_id),
        )

    def tampered_object(self, object_id, mutate):
        original_get = self.service.objects.get

        async def tampered(candidate):
            raw = await original_get(candidate)
            if candidate == object_id:
                value = json.loads(raw)
                mutate(value)
                return json.dumps(value, sort_keys=True).encode()
            return raw
        return patch.object(self.service.objects, "get", new=tampered)

    async def test_reobservation_dispatch_rejects_expired_authority(self):
        submission_id = await self.blocked_push(install_graph=True)
        await self.reobserve_blocked(submission_id, self.reobservation_request(submission_id))
        _turn, prepared = await self.prepared_settlement_scope(submission_id)
        async with self.database.sessions() as db:
            consent = await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "consent"),
            )
        with self.tampered_object(
            consent.object_id,
            lambda value: value.update(expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat()),
        ), self.assertRaisesRegex(PermissionError, "expired"):
            await self.dispatch_decision(prepared, submission_id)

    async def test_reobservation_dispatch_rejects_tampering(self):
        submission_id = await self.blocked_push(install_graph=True)
        await self.reobserve_blocked(submission_id, self.reobservation_request(submission_id))
        _turn, prepared = await self.prepared_settlement_scope(submission_id)
        async with self.database.sessions() as db:
            consent = await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "consent"),
            )
            success = await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
            )
        cases = (
            (success.object_id, lambda value: value["observation"].update(sha="c" * 40),
             "fresh push observation is invalid"),
            (success.object_id, lambda value: value["policy"].update(diagnostic_jobs=[]),
             "reobservation policy does not match"),
            (success.object_id, lambda value: value.update(decision_id="f" * 64),
             "success does not match"),
            (consent.object_id, lambda value: value["request"].update(pipeline_id=24),
             "consent does not match"),
            (consent.object_id, lambda value: value.update(
                expires_at=(datetime.fromisoformat(value["started_at"]) + timedelta(minutes=10)).isoformat(),
            ), "not fresh or bounded"),
        )
        for object_id, mutate, message in cases:
            with self.subTest(object_id=object_id, message=message), \
                    self.tampered_object(object_id, mutate), \
                    self.assertRaisesRegex(PermissionError, message):
                await self.dispatch_decision(prepared, submission_id)

    async def test_reobservation_rejects_disappearing_required_trigger(self):
        submission_id = await self.blocked_push()
        self.complete_push_observation()
        self.transport.bridge_rows = []
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        with self.assertRaisesRegex(PermissionError, "missing from the fresh inventory"):
            await self.service.reobserve_push(
                owner, "session", self.reobservation_request(submission_id),
            )
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
            ))
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_reobservation_rejects_unselected_required_job_disappearance(self):
        submission_id = await self.blocked_push()
        self.complete_push_observation()
        self.transport.job_rows = [
            row for row in self.transport.job_rows if row["name"] != "build:required"
        ]
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        with self.assertRaisesRegex(PermissionError, "missing from the fresh inventory"):
            await self.service.reobserve_push(
                owner, "session", self.reobservation_request(submission_id),
            )
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
            ))
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_reobservation_dispatch_rejects_inventory_substitutions(self):
        submission_id = await self.blocked_push(install_graph=True)
        await self.reobserve_blocked(submission_id, self.reobservation_request(submission_id))
        _turn, prepared = await self.prepared_settlement_scope(submission_id)
        async with self.database.sessions() as db:
            success = await db.get(
                AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
            )

        def trigger_id(value):
            value["observation"]["trigger_jobs"][0]["id"] = 9

        def job_stage(value):
            value["observation"]["jobs"][0]["stage"] = "deploy"

        def job_allow_failure(value):
            value["observation"]["jobs"][0]["allow_failure"] = True

        def move_job_to_bridge(value):
            observation = value["observation"]
            job = next(row for row in observation["jobs"] if row["name"] == "build:required")
            observation["jobs"] = [row for row in observation["jobs"] if row is not job]
            observation["trigger_jobs"].append({**job, "downstream_pipeline": None})

        def move_bridge_to_job(value):
            observation = value["observation"]
            bridge = observation["trigger_jobs"][0]
            observation["trigger_jobs"] = []
            observation["jobs"].append({
                key: item for key, item in bridge.items() if key != "downstream_pipeline"
            })

        def duplicate_id(value):
            value["observation"]["jobs"][1]["id"] = value["observation"]["jobs"][0]["id"]

        def duplicate_name(value):
            value["observation"]["jobs"][1]["name"] = value["observation"]["jobs"][0]["name"]

        def extra_job(value):
            value["observation"]["jobs"].append({
                "id": 99, "name": "extra:required", "stage": "test", "status": "success",
                "allow_failure": False, "started_at": UPDATED, "finished_at": UPDATED,
                "pipeline": {
                    "id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH,
                },
            })

        def remove_required_job(value):
            value["observation"]["jobs"] = [
                row for row in value["observation"]["jobs"] if row["name"] != "build:required"
            ]

        def missing_jobs(value):
            value["observation"].pop("jobs")

        def malformed_job(value):
            value["observation"]["jobs"][0].pop("name")

        def malformed_observation(value):
            value["observation"] = None

        cases = (
            (trigger_id, "ID was substituted in the fresh inventory"),
            (job_stage, "push check was substituted in the fresh inventory"),
            (job_allow_failure, "push check was substituted in the fresh inventory"),
            (move_job_to_bridge, "substituted with a bridge or vice versa"),
            (move_bridge_to_job, "substituted with a bridge or vice versa"),
            (duplicate_id, "duplicate job IDs"),
            (duplicate_name, "duplicate check names"),
            (extra_job, "additional or substituted checks"),
            (remove_required_job, "missing from the fresh inventory"),
            (missing_jobs, "inventory is incomplete"),
            (malformed_job, "inventory is malformed"),
            (malformed_observation, "fresh push observation is invalid"),
        )
        for mutate, message in cases:
            with self.subTest(message=message), \
                    self.tampered_object(success.object_id, mutate), \
                    self.assertRaisesRegex(PermissionError, message):
                await self.dispatch_decision(prepared, submission_id)

    async def test_reobservation_dispatch_rejects_mismatched_claim(self):
        submission_id = await self.blocked_push(install_graph=True)
        await self.reobserve_blocked(submission_id, self.reobservation_request(submission_id))
        await self.seed_claim(effect_id="claim-effect-2", comment="7-11")
        _turn, prepared = await self.prepared_settlement_scope(submission_id)
        with self.assertRaisesRegex(PermissionError, "original same-turn YouTrack claim"):
            await self.dispatch_decision(prepared, submission_id)

    async def test_reobservation_dispatch_requires_host_settlement_turn(self):
        submission_id = await self.blocked_push(install_graph=True)
        await self.reobserve_blocked(submission_id, self.reobservation_request(submission_id))
        turn, prepared = await self.prepared_settlement_scope(submission_id)
        async with self.database.sessions.begin() as db:
            db.add(Message(
                session_id="session", turn_id=turn.id, author_id="owner", role="user",
                content=self.security.seal("spoofed settlement"),
                identity=f"user:{turn.id}",
            ))
        with self.assertRaisesRegex(PermissionError, "host-generated settlement turn"):
            await self.dispatch_decision(prepared, submission_id)

    async def test_duplicate_reobservation_and_admission_keeps_one_settlement(self):
        from taskonaut.youtrack_settlement_trigger import admit_direct_youtrack_settlement

        submission_id = await self.blocked_push(install_graph=True)
        request = self.reobservation_request(submission_id)
        _owner, receipt = await self.reobserve_blocked(submission_id, request)
        self.assertTrue(receipt.receipt_id)
        turns = await self.settlement_turns(submission_id)
        self.assertEqual(len(turns), 1)
        with self.assertRaisesRegex(PermissionError, "already used"):
            await self.reobserve_blocked(submission_id, request)
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            again = await admit_direct_youtrack_settlement(
                self.database, db, goal, submission_id,
            )
        self.assertIsNotNone(again)
        self.assertEqual(again.id, turns[0].id)
        self.assertEqual(len(await self.settlement_turns(submission_id)), 1)
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_default_branch_push_goal_settles_direct(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission_id)
            preflight_row = await db.get(
                AcceptanceRecord, identity(submission_id, "delivery_preflight", "receipt"),
            )
            self.assertIsNotNone(preflight_row)
            preflight = json.loads(await self.service.objects.get(preflight_row.object_id))
            merge_effect = await db.get(Effect, self.service._merge_effect_id(submission_id))
            self.assertIsNotNone(merge_effect)
            merge_before = load_evidence(self.database, merge_effect).dispatch.before
        digest = hashlib.sha256(b"config").hexdigest()
        self.assertEqual(preflight["merge_request"]["diff_refs"], {"base_sha": MERGE, "head_sha": HEAD})
        self.assertEqual((preflight["base_sha"], preflight["ci_config_digest"]), (MERGE, digest))
        self.assertEqual(merge_before["final_diff_refs"], {"base_sha": MERGE, "head_sha": HEAD})
        self.assertEqual(merge_before["publication_ci"], preflight)
        self.assertEqual(
            {item.name for item in final.required_checks} & {"build", "deploy"},
            {"build", "deploy"},
        )
        self.assertIn("pipeline", {item.name for item in final.required_checks})
        result = await self.settle(submission_id)
        decision = result["decision"]
        self.assertTrue(decision.direct_goal)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.sha, HEAD)
        self.assertEqual(decision.pipeline_url, "https://gitlab.example/p/-/pipelines/23")

    async def test_unavailable_push_observation_never_settles(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.push_status = "success"
        self.transport.incomplete = True
        with patch("taskonaut.acceptance_service.DEFAULT_PUSH_OBSERVATION_WINDOW", timedelta(0)):
            self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission_id)
            marker = await db.get(AcceptanceRecord, identity(submission_id, "delivery_push", "unavailable"))
            self.assertIsNotNone(marker)
            retained = json.loads(await self.service.objects.get(marker.object_id))
        self.assertFalse(final.accepted)
        self.assertIn("delivery_push_observation_unavailable", [gap.code for gap in final.gaps])
        self.assertEqual((retained["state"], retained["merge_sha"], retained["source"]),
                         ("unavailable", MERGE, "push"))
        await self.add_settlement_turn()
        with self.assertRaisesRegex(PermissionError, "goal is not complete"):
            await self.settle(submission_id)

    async def test_blocked_decision_links_exact_complete_push_inventory(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.push_status = "failed"
        self.transport.job_rows[0]["status"] = "failed"
        self.assertTrue(await self.service.advance(submission_id))
        async with self.database.sessions() as db:
            _, value = await self.service.load(db, submission_id)
            final = await self.service.final(db, submission_id)
            merge = await self.service._merge_record(db, submission_id)
            self.assertFalse(final.accepted)
            observation, reference = await decision_linked_push_observation(
                db, self.service, submission_id, value, final, merge,
            )
            self.assertEqual(observation["pipeline"]["id"], 23)
            self.assertEqual(observation["sha"], MERGE)
            self.assertEqual(observation["jobs"][0]["status"], "failed")
            self.assertTrue(reference)
            original_get = self.service.objects.get

            async def incomplete(object_id):
                raw = await original_get(object_id)
                if object_id == reference:
                    provider = json.loads(raw)
                    provider["observation"]["complete"] = False
                    return json.dumps(provider).encode()
                return raw

            with patch.object(self.service.objects, "get", new=incomplete), \
                    self.assertRaisesRegex(PermissionError, "push evidence is invalid"):
                await decision_linked_push_observation(
                    db, self.service, submission_id, value, final, merge,
                )
            with patch.object(self.service, "matches_final_summary", return_value=True), \
                    self.assertRaisesRegex(PermissionError, "observations are unavailable or ambiguous"):
                await decision_linked_push_observation(
                    db, self.service, submission_id, value,
                    final.model_copy(update={"receipt_references": (merge.receipt_id,)}), merge,
                )
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_owner_reobserves_blocked_push_once(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.job_rows[0].update(name="quality:inspect", status="failed", allow_failure=True)
        self.transport.job_rows.append({
            "id": 6, "name": "publish:package", "stage": "release", "status": "created",
            "allow_failure": True, "started_at": None, "finished_at": None,
            "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH},
        })
        self.transport.bridge_rows[0].update(name="deploy:preview", status="pending", downstream_pipeline=None)
        self.assertTrue(await self.service.advance(submission_id))
        request = PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23, diagnostic_jobs=("quality:inspect",),
            deferred_publication_jobs=("publish:package",), consent=True,
        )
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
            before = await self.service.final(db, submission_id)
        self.assertIn("check_not_successful:quality:inspect:failed", {gap.code for gap in before.gaps})
        self.assertIn("check_pending:publish:package", {gap.code for gap in before.gaps})
        self.assertIn("check_pending:deploy:preview", {gap.code for gap in before.gaps})
        self.transport.job_rows[1]["status"] = "manual"
        self.transport.bridge_rows[0]["status"] = "success"
        with self.assertRaisesRegex(PermissionError, "not the decision-linked pipeline"):
            await self.service.reobserve_push(owner, "session", request.model_copy(update={"pipeline_id": 24}))
        with self.assertRaisesRegex(PermissionError, "gap outside"):
            await self.service.reobserve_push(
                owner, "session", request.model_copy(update={"diagnostic_jobs": ()}),
            )
        with self.assertRaisesRegex(PermissionError, "no longer current"):
            await self.service.reobserve_push(User(id="other", enabled=True), "session", request)
        from taskonaut.acceptance_evidence import routes as evidence_routes

        async def authenticated_owner():
            return owner

        app = FastAPI()
        app.include_router(evidence_routes(SimpleNamespace(database=self.database), authenticated_owner))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/sessions/session/goal/push-reobservation", json=request.model_dump(mode="json"),
            )
        self.assertEqual(response.status_code, 200, response.text)
        receipt_id = response.json()["receipt_id"]
        async with self.database.sessions() as db:
            record = await db.get(AcceptanceRecord, receipt_id)
            saved = json.loads(await self.service.objects.get(record.object_id))
            self.assertEqual(saved["observation"]["pipeline"]["id"], 23)
            self.assertEqual(saved["policy"]["diagnostic_jobs"], ["quality:inspect"])
            self.assertEqual(saved["policy"]["deferred_publication_jobs"], ["publish:package"])
            self.assertEqual(await self.service.final(db, submission_id), before)
            self.assertEqual((await db.get(Goal, "session")).status, "blocked")
        with self.assertRaisesRegex(PermissionError, "already used"):
            await self.service.reobserve_push(owner, "session", request)
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_failed_fresh_push_is_not_retried(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.job_rows[0]["status"] = "failed"
        self.transport.job_rows[0]["allow_failure"] = True
        self.assertTrue(await self.service.advance(submission_id))
        request = PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23, diagnostic_jobs=("build",),
            deferred_publication_jobs=(), consent=True,
        )
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        self.transport.push_status = "failed"
        with self.assertRaisesRegex(PermissionError, "does not meet"):
            await self.service.reobserve_push(owner, "session", request)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(
                AcceptanceRecord, identity(submission_id, "push_reobservation", "success"),
            ))
        with self.assertRaisesRegex(PermissionError, "already used"):
            await self.service.reobserve_push(owner, "session", request)
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_reobservation_rejects_other_gaps_and_lost_claim(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.job_rows[0].update(status="failed", allow_failure=True)
        self.transport.bridge_rows[0]["status"] = "failed"
        self.assertTrue(await self.service.advance(submission_id))
        request = PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23, diagnostic_jobs=("build",),
            deferred_publication_jobs=(), consent=True,
        )
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        with self.assertRaisesRegex(PermissionError, "gap outside"):
            await self.service.reobserve_push(owner, "session", request)
        async with self.database.sessions.begin() as db:
            claim = await db.get(Effect, "claim-effect")
            claim.state = "not_dispatched"
        with self.assertRaisesRegex(PermissionError, "original same-turn YouTrack claim"):
            await self.service.reobserve_push(owner, "session", request)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(
                AcceptanceRecord, identity(submission_id, "push_reobservation", "consent"),
            ))
        self.assertEqual(self.transport.merge_calls, 1)

    def test_reobservation_requires_strict_pipeline_and_consent(self):
        body = {
            "submission_id": "a" * 64, "pipeline_id": 23, "diagnostic_jobs": [],
            "deferred_publication_jobs": [], "consent": True,
        }
        for field, invalid in (("pipeline_id", True), ("pipeline_id", "23"), ("pipeline_id", 0),
                               ("consent", 1), ("consent", "true"), ("consent", False)):
            with self.subTest(field=field, value=invalid), self.assertRaises(ValidationError):
                PushReobservationRequest.model_validate({**body, field: invalid})

    async def reject_changed_publication(self, change):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.job_rows[0].update(name="quality:inspect", status="failed", allow_failure=True)
        publication = {
            "id": 6, "name": "publish:package", "stage": "release", "status": "created",
            "allow_failure": True, "started_at": None, "finished_at": None,
            "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH},
        }
        self.transport.job_rows.append(publication)
        self.assertTrue(await self.service.advance(submission_id))
        publication["status"] = "manual"
        change(publication)
        request = PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23, diagnostic_jobs=("quality:inspect",),
            deferred_publication_jobs=("publish:package",), consent=True,
        )
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        with self.assertRaises(PermissionError):
            await self.service.reobserve_push(owner, "session", request)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(
                AcceptanceRecord, identity(submission_id, "push_reobservation", "success"),
            ))
        self.assertEqual(self.transport.merge_calls, 1)

    async def test_reobservation_rejects_substituted_publication(self):
        await self.reject_changed_publication(lambda job: job.update(id=7))

    async def test_reobservation_rejects_started_publication(self):
        await self.reject_changed_publication(lambda job: job.update(started_at=UPDATED))

    async def test_reobservation_rejects_unstarted_nonmanual_publication(self):
        await self.reject_changed_publication(lambda job: job.update(status="created"))

    async def test_reobservation_rejects_incomplete_fresh_inventory(self):
        await self.reject_changed_publication(lambda job: setattr(self.transport, "incomplete", True))

    async def test_reobservation_rejects_historically_started_publication(self):
        submission_id = await self.prepare_reviewed_delivery()
        await self.seed_claim()
        self.transport.job_rows[0].update(name="quality:inspect", status="failed", allow_failure=True)
        self.transport.job_rows.append({
            "id": 6, "name": "publish:package", "stage": "release", "status": "created",
            "allow_failure": True, "started_at": UPDATED, "finished_at": None,
            "pipeline": {"id": 23, "project_id": 1, "sha": MERGE, "ref": TARGET_BRANCH},
        })
        self.assertTrue(await self.service.advance(submission_id))
        request = PushReobservationRequest(
            submission_id=submission_id, pipeline_id=23, diagnostic_jobs=("quality:inspect",),
            deferred_publication_jobs=("publish:package",), consent=True,
        )
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
        with self.assertRaisesRegex(PermissionError, "opted-in category"):
            await self.service.reobserve_push(owner, "session", request)

    async def test_direct_push_settlement_rejects_mr_head_pipeline(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions() as db:
            row = await db.get(AcceptanceSubmission, submission_id)
        original_get = self.service.objects.get

        async def tampered(object_id):
            raw = await original_get(object_id)
            if object_id == row.object_id:
                value = json.loads(raw)
                value["candidate"]["subject"]["pipeline_id"] = 11
                return json.dumps(value, sort_keys=True).encode()
            return raw

        with (
            patch.object(self.service.objects, "get", new=tampered),
            self.assertRaisesRegex(PermissionError, "default-branch push policy does not match"),
        ):
            await self.settle(submission_id)

    async def test_direct_push_settlement_requires_sealed_preflight_proof(self):
        submission_id = await self.accepted_direct()
        async with self.database.sessions() as db:
            preflight = await db.get(
                AcceptanceRecord, identity(submission_id, "delivery_preflight", "receipt"),
            )
        self.assertIsNotNone(preflight)
        original_get = self.service.objects.get
        for field, value, message in (
            ("ci_config_digest", "0" * 64, "sealed protected config"),
            ("base_sha", HEAD, "sealed protected config"),
            (("diff_refs", "head_sha"), "e" * 40, "does not match the default push delivery"),
        ):
            async def tampered(object_id, field=field, value=value):
                raw = await original_get(object_id)
                if object_id == preflight.object_id:
                    record = json.loads(raw)
                    if isinstance(field, tuple):
                        record["merge_request"][field[0]][field[1]] = value
                    else:
                        record[field] = value
                    return json.dumps(record, sort_keys=True).encode()
                return raw
            with (
                self.subTest(field=field),
                patch.object(self.service.objects, "get", new=tampered),
                self.assertRaisesRegex(PermissionError, message),
            ):
                await self.settle(submission_id)

    async def test_direct_push_settlement_requires_own_merge_pipeline(self):
        submission_id = await self.accepted_direct()
        provider = await self.provider_record(submission_id)
        original_get = self.service.objects.get

        async def tampered(object_id):
            raw = await original_get(object_id)
            if object_id == provider.object_id:
                record = json.loads(raw)
                record["observation"]["sha"] = HEAD
                record["observation"]["pipeline"]["sha"] = HEAD
                return json.dumps(record, sort_keys=True).encode()
            return raw

        with (
            patch.object(self.service.objects, "get", new=tampered),
            self.assertRaisesRegex(PermissionError, "provider evidence is invalid"),
        ):
            await self.settle(submission_id)

    async def test_direct_push_settlement_requires_exact_bridge_inventory_and_project_url(self):
        submission_id = await self.accepted_direct()
        provider = await self.provider_record(submission_id)
        original_get = self.service.objects.get
        for mutate, message in (
            (lambda record: record["observation"].__setitem__("trigger_jobs", []),
             "was not confirmed successful"),
            (lambda record: record["observation"]["pipeline"].__setitem__(
                "web_url", "https://gitlab.example/other/-/pipelines/23",
            ), "pipeline and merge request belong to different projects"),
        ):
            async def tampered(object_id, mutate=mutate):
                raw = await original_get(object_id)
                if object_id == provider.object_id:
                    record = json.loads(raw)
                    mutate(record)
                    return json.dumps(record, sort_keys=True).encode()
                return raw
            with (
                patch.object(self.service.objects, "get", new=tampered),
                self.assertRaisesRegex(PermissionError, message),
            ):
                await self.settle(submission_id)


if __name__ == "__main__":
    unittest.main()
