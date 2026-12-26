"""Authored result contracts: pinned acceptance, host evidence and explicit refusals."""

import copy
import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.acceptance import AcceptanceDecision, acceptance_gap
from taskonaut.acceptance_contracts import (
    BrowserAcceptancePolicy,
    BrowserAssertion,
    GitAcceptancePolicy,
    GitSubject,
    RuntimeRequirement,
)
from taskonaut.acceptance_models import AcceptanceDispatch
from taskonaut.acceptance_service import settlement_summary
from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    GraphResultReceipt,
    NodeResult,
    parameters_for_entry,
    resolve_launch_parameters,
)
from taskonaut.agent_graph_instance import LaunchInputs, record_inputs
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphRevision,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.browser import browser_capability
from taskonaut.goal_contracts import EngineeringGoalTerms
from taskonaut.goal_models import Goal
from taskonaut.models import Artifact, Base, Event, Turn, User

SHA = "a" * 40
GRAPH = {
    "id": "result",
    "name": "Result",
    "entry_node_id": "worker",
    "nodes": [{
        "kind": "agent", "id": "worker", "label": "Worker",
        "selection": {"model": "test", "effort": None}, "outcomes": ["done"],
        "outputs": ["report", "merge_request"],
    }],
    "edges": [{"id": "end", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None}],
}


def graph(contract=None, node_outputs=("report", "merge_request")):
    definition = copy.deepcopy(GRAPH)
    definition["nodes"][0]["outputs"] = list(node_outputs)
    if contract is not None:
        definition["result_contract"] = contract
    return definition


def contract(**overrides):
    value = {
        "version": 1,
        "terminal_edges": ["end"],
        "inputs": [],
        "outputs": [{"name": "report", "type": "string"}],
        "predicate": None,
        "required_artifacts": [],
        "evidence": [{"kind": "revision"}],
    }
    value.update(overrides)
    return value


class ResultContractValidationTests(unittest.TestCase):
    def test_terminal_edge_outputs_are_typed_by_the_authored_contract(self):
        definition = AgentGraphDefinition.model_validate(graph(contract(
            outputs=[{"name": "report", "type": "string"}, {"name": "merge_request", "type": "string"}],
        )))
        self.assertEqual(definition.result_contract.outputs[1].type, "string")
        self.assertIsNone(AgentGraphDefinition.model_validate(graph()).result_contract)

    def test_contract_edges_must_be_terminal_and_outputs_declared(self):
        broken = graph(contract(terminal_edges=["missing"]))
        with self.assertRaisesRegex(ValueError, "existing terminal edges"):
            AgentGraphDefinition.model_validate(broken)
        broken = graph(contract(outputs=[{"name": "undeclared", "type": "string"}]))
        with self.assertRaisesRegex(ValueError, "declared by the terminal node"):
            AgentGraphDefinition.model_validate(broken)

    def test_contract_reuses_the_canonical_predicate_validator(self):
        with self.assertRaisesRegex(ValueError, "Unauthorized AST syntax"):
            AgentGraphDefinition.model_validate(graph(contract(predicate="outputs.report == 'ok'")))
        validated = AgentGraphDefinition.model_validate(graph(contract(
            predicate="len(outputs['report']) > 2",
        )))
        self.assertEqual(validated.result_contract.predicate, "len(outputs['report']) > 2")

    def test_contract_needs_a_typed_requirement(self):
        with self.assertRaisesRegex(ValueError, "at least one typed requirement"):
            AgentGraphDefinition.model_validate(graph(contract(outputs=[], evidence=[])))
        with self.assertRaisesRegex(ValueError, "Unsupported result contract version"):
            AgentGraphDefinition.model_validate(graph(contract(version=2)))


class ResultContractHarness:
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(
            authority_identity=("test", "test", "litellm", None, ("admin", "member")),
            protocol="responses", decision_bound=None,
            authorize=lambda _role: None,
        )
        self.security = SimpleNamespace(
            seal=lambda value: b"sealed:" + value.encode(),
            unseal=lambda value: value.removeprefix(b"sealed:"),
        )
        self.objects = SimpleNamespace(put=AsyncMock(return_value="conversation"))
        self.database = SimpleNamespace(
            sessions=self.sessions,
            security=self.security,
            settings=SimpleNamespace(route_for=lambda _alias: self.route),
            authorize_scope=AsyncMock(),
        )
        self.graphs = AgentGraphs(self.database)
        self.conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def seed(self, definition, *, turn_id="turn", session_id="session", artifacts=(), goal=None, parameters=None):
        manifest = AgentGraphDefinition.model_validate(definition)
        routes = self.graphs.route_pins(manifest)
        actor_id = f"actor-{turn_id}"
        async with self.sessions.begin() as db:
            db.add(User(id=actor_id, username=actor_id, display_name="Actor", password="p", role="admin",
                        enabled=True, auth_version="v1"))
            turn = Turn(id=turn_id, session_id=session_id, actor_id=actor_id, request_key=turn_id,
                        request_fingerprint="f", prompt=self.security.seal("fixture"), model="test",
                        status="running", workflow_id=f"taskonaut-turn-{turn_id}")
            db.add(turn)
            if parameters is not None:
                record_inputs(self.database, db, turn, LaunchInputs(parameters=parameters), start_instance=False)
            db.add(AgentGraphAdmission(
                turn_id=turn_id, root_turn_id=turn_id, graph_id=manifest.id, revision=1,
                revision_digest="a" * 64, manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id=turn_id, node_id=manifest.entry_node_id, visit=1,
                                 transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id=turn_id, ordinal=1, node_id=manifest.entry_node_id,
                                   started_at=datetime.now(UTC).isoformat()))
            for artifact in artifacts:
                db.add(artifact)
            if goal is not None:
                db.add(goal)
        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, turn_id)
        return SimpleNamespace(
            turn_id=turn_id, session_id=session_id, actor_id=actor_id, model="test",
            graph=binding, acceptance_review_id=None, authority_id=None,
        )

    async def complete(self, scope, output):
        return await self.graphs.complete(scope, output, self.conversation, self.objects)

    async def receipt(self, turn_id="turn"):
        async with self.sessions() as db:
            event = await db.scalar(
                select(Event).where(Event.identity == f"graph-result:{turn_id}:root"),
            )
            self.assertIsNotNone(event)
            return GraphResultReceipt.model_validate_json(self.security.unseal(event.content))

    async def run_state(self, turn_id="turn"):
        async with self.sessions() as db:
            return (await db.get(AgentGraphRun, turn_id)).state

class ResultContractExecutionTests(ResultContractHarness, unittest.IsolatedAsyncioTestCase):
    async def test_terminal_comparison_checks_the_admitted_pipeline_pair(self):
        names = ("project_id", "pipeline_a", "pipeline_b")
        authored = graph(contract(
            inputs=[{"name": name, "type": "integer"} for name in names],
            outputs=[{"name": name, "type": "integer"} for name in names],
            predicate=" and ".join(f"outputs['{name}'] == inputs['{name}']" for name in names),
        ), node_outputs=names)
        authored["parameters"] = [
            {"key": name, "label": name, "type": "integer", "required": True} for name in names
        ]
        node = authored["nodes"][0]
        del node["selection"]
        node.update(kind="deterministic", operation="gitlab_pipeline_ci_compare", grant_id="gitlab-fixture",
                    success_outcome="done", inputs={name: {"kind": "input", "key": name} for name in names})
        parameters = dict(zip(names, (5, 14, 17), strict=True))
        for key, observed, expected in (("matching", parameters, "satisfied"),
                                         ("foreign", parameters | {"pipeline_b": 18}, "unsatisfied")):
            with self.subTest(case=key):
                scope = await self.seed(authored, turn_id=key, parameters=parameters)
                self.assertTrue(await self.complete(scope, NodeResult(outcome="done", summary="Compared", data=observed)))
                receipt = await self.receipt(key)
                self.assertEqual(receipt.state, expected)
                self.assertIs(receipt.predicate_result, expected == "satisfied")
                self.assertEqual([reason.code for reason in receipt.reasons],
                                 [] if expected == "satisfied" else ["predicate_false"])

    async def test_terminal_contract_uses_parameters_resolved_at_external_admission(self):
        for case, declaration, supplied in (
            ("defaulted", {"default": 7}, {}),
            ("required", {"required": True}, {"threshold": 7}),
        ):
            with self.subTest(case=case):
                authored = graph(contract(
                    inputs=[{"name": "threshold", "type": "integer"}],
                    outputs=[{"name": "count", "type": "integer"}],
                    predicate="outputs['count'] >= inputs['threshold']",
                ), node_outputs=("count",))
                authored["parameters"] = [
                    {"key": "threshold", "label": "Threshold", "type": "integer", **declaration}
                ]
                manifest = AgentGraphDefinition.model_validate(authored)
                parameters = resolve_launch_parameters(parameters_for_entry(manifest, "worker"), supplied)
                self.assertEqual(parameters, {"threshold": 7})
                scope = await self.seed(authored, turn_id=case, parameters=parameters)
                self.assertTrue(await self.complete(
                    scope, NodeResult(outcome="done", summary="Counted", data={"count": 7}),
                ))
                receipt = await self.receipt(case)
                self.assertEqual(receipt.state, "satisfied")
                self.assertIs(receipt.predicate_result, True)
                self.assertEqual(receipt.reasons, ())

    async def test_authored_output_artifact_and_predicate_accept_the_terminal_result(self):
        scope = await self.seed(graph(contract(
            outputs=[{"name": "report", "type": "string"}],
            predicate="outputs['report'] == 'complete'",
            required_artifacts=[{"name": "out/report.md", "media_type": "text/markdown"}],
        )), artifacts=[Artifact(
            id="a1", session_id="session", turn_id="turn", name="out/report.md",
            media_type="text/markdown", digest="d" * 64, content_hash="e" * 64, size=12,
        )])
        terminal = await self.complete(scope, NodeResult(
            outcome="done", summary="Complete", data={"report": "complete"},
            artifacts=("a1",),
        ))
        self.assertTrue(terminal)
        self.assertEqual(await self.run_state(), "completed")
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied")
        self.assertTrue(receipt.predicate_result)
        self.assertEqual(receipt.terminal_edge, "end")
        self.assertIn("artifact", {item.kind for item in receipt.evidence})
        self.assertIn("revision", {item.kind for item in receipt.evidence})
        self.assertEqual(receipt.contract.predicate, "outputs['report'] == 'complete'")
        self.assertEqual(receipt.policy["revision"][:2], ["result", 1])
        self.assertEqual(receipt.manifest_digest, receipt.policy["manifest_digest"])

    async def test_missing_output_and_required_artifact_are_explicit_unsatisfied_reasons(self):
        scope = await self.seed(graph(contract(outputs=[{"name": "report", "type": "string"}])))
        await self.complete(scope, NodeResult(outcome="done", summary="Empty"))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "unsatisfied")
        self.assertEqual(await self.run_state(), "blocked")
        self.assertIn("output_missing", {item.code for item in receipt.reasons})

        scope = await self.seed(graph(contract(
            outputs=[], required_artifacts=[{"name": "out/report.md"}],
        )), turn_id="artifact-turn")
        await self.complete(scope, NodeResult(outcome="done", summary="No artifact"))
        receipt = await self.receipt("artifact-turn")
        self.assertEqual(receipt.state, "unsatisfied")
        self.assertIn("artifact_missing", {item.code for item in receipt.reasons})

    async def test_forged_foreign_and_stale_artifacts_fail_the_contract(self):
        cases = (
            ("forged", None, "turn", "artifact_unavailable"),
            ("foreign", "other-session", "turn", "artifact_foreign"),
            ("stale", "session", "other-turn", "artifact_stale"),
        )
        for index, (name, session_id, turn_id, code) in enumerate(cases):
            with self.subTest(name):
                artifact_id = f"a{index}"
                artifacts = () if session_id is None else [Artifact(
                    id=artifact_id, session_id=session_id, turn_id=turn_id, name="out/report.md",
                    media_type="text/markdown", digest="d" * 64, content_hash="e" * 64, size=12,
                )]
                scope = await self.seed(graph(contract(
                    outputs=[], required_artifacts=[{"name": "out/report.md"}],
                )), turn_id=f"{name}-turn", artifacts=artifacts)
                await self.complete(scope, NodeResult(
                    outcome="done", summary="Claimed", artifacts=(artifact_id,),
                ))
                receipt = await self.receipt(f"{name}-turn")
                self.assertEqual(receipt.state, "failed")
                self.assertIn(code, {item.code for item in receipt.reasons})
                self.assertEqual(await self.run_state(f"{name}-turn"), "blocked")

    async def test_typed_inputs_outputs_and_retry_settle_the_same_receipt(self):
        scope = await self.seed(graph(contract(
            inputs=[{"name": "prompt", "type": "string"}],
            outputs=[{"name": "report", "type": "string"}],
            predicate="len(inputs['prompt']) > 2 and outputs['report'] == 'ok'",
        )))
        output = NodeResult(outcome="done", summary="Typed", data={"report": "ok"})
        self.assertTrue(await self.complete(scope, output))
        first = await self.receipt()
        self.assertEqual(first.state, "satisfied")
        self.assertTrue(await self.complete(scope, output))
        second = await self.receipt()
        self.assertEqual(first.evaluated_at, second.evaluated_at)
        self.assertEqual(first.contract_digest, second.contract_digest)

    async def test_missing_input_wrong_type_and_unknown_input_are_explicit(self):
        cases = (
            ("missing", contract(inputs=[{"name": "context", "type": "string"}], outputs=[]), {},
             "input_missing"),
            ("type", contract(inputs=[{"name": "prompt", "type": "integer"}], outputs=[]), {},
             "input_type"),
            ("output-type", contract(outputs=[{"name": "report", "type": "integer"}]), {"report": "text"},
             "output_type"),
        )
        for name, definition, data, code in cases:
            with self.subTest(name):
                scope = await self.seed(graph(definition), turn_id=f"{name}-turn")
                await self.complete(scope, NodeResult(outcome="done", summary=name, data=data))
                receipt = await self.receipt(f"{name}-turn")
                self.assertEqual(receipt.state, "unsatisfied")
                self.assertIn(code, {item.code for item in receipt.reasons})
                self.assertEqual(await self.run_state(f"{name}-turn"), "blocked")

    async def test_the_admitted_revision_keeps_its_contract_after_a_newer_publication(self):
        scope = await self.seed(graph(contract(outputs=[], evidence=[{"kind": "revision"}])))
        newer = graph(contract(outputs=[], required_artifacts=[{"name": "never/referenced.md"}]))
        newer_text = json.dumps(newer, sort_keys=True, separators=(",", ":"))
        async with self.sessions.begin() as db:
            db.add(AgentGraphRevision(
                graph_id="result", revision=2, definition=newer_text,
                digest=hashlib.sha256(newer_text.encode()).hexdigest(), author_id="actor",
            ))
        await self.complete(scope, NodeResult(outcome="done", summary="Pinned"))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied")
        self.assertEqual(receipt.contract.required_artifacts, ())

    async def test_a_historical_graph_without_a_contract_still_completes(self):
        scope = await self.seed(graph())
        self.assertTrue(await self.complete(scope, NodeResult(
            outcome="done", summary="Legacy", data={"report": "legacy", "merge_request": ""},
        )))
        self.assertEqual(await self.run_state(), "completed")
        async with self.sessions() as db:
            event = await db.scalar(select(Event).where(Event.identity == "graph-result:turn:root"))
        self.assertIsNone(event)



class AcceptanceEvidenceTests(ResultContractHarness, unittest.IsolatedAsyncioTestCase):
    def goal(self, *, session_id="session", submission_id="submission", accepted=True, generation=1,
             candidate_session=None, phase="source", runtime=None):
        subject = GitSubject(origin="https://gitlab.example", project_id="42", sha=SHA)
        summary = settlement_summary(
            submission_id=submission_id,
            candidate={"session_id": candidate_session or session_id, "generation": generation,
                       "phase": phase, "subject": subject.model_dump(mode="json")},  # type: ignore[arg-type]
            decision=AcceptanceDecision(
                outcome="accepted" if accepted else "blocked",
                gaps=() if accepted else (acceptance_gap("review_changes_requested"),),
                advisories=(), receipt_ids=("receipt-1",),
            ),
            pending=not accepted, recorded=accepted,
        )
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=("grant:git",), allowed_effects=("read",), deadline=None,
            acceptance_phase=phase,
            acceptance_policy=GitAcceptancePolicy(
                grant_id="git", project_id="42", ref="develop", pipeline_source="push",
            ),
            runtime_requirement=runtime,
        )
        return Goal(
            session_id=session_id, owner_id=f"actor-{session_id}", auth_version=1,
            objective=self.security.seal("goal"), status="active", generation=1, model="test",
            grants_key="g", token_budget=None,
            contract_terms=self.security.seal(terms.model_dump_json()),
            acceptance_summary=self.security.seal(summary.model_dump_json()),
        )

    async def dispatch(self, submission_id="submission", state="accepted"):
        async with self.sessions.begin() as db:
            db.add(AcceptanceDispatch(submission_id=submission_id, state=state, summary="{}"))

    async def test_accepted_source_and_runtime_receipts_are_host_observed(self):
        runtime = RuntimeRequirement(target="grant:git", artifact_id="image", source_sha=SHA)
        await self.dispatch()
        scope = await self.seed(graph(contract(
            outputs=[], evidence=[{"kind": "source"}, {"kind": "target"}, {"kind": "acceptance"}],
            predicate="evidence['acceptance']['accepted'] == True and evidence['target']['source_sha'] == evidence['source']['sha']",
        )), goal=self.goal(phase="runtime", runtime=runtime))
        await self.complete(scope, NodeResult(outcome="done", summary="Accepted"))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied", receipt.reasons)
        self.assertEqual(
            {item.kind for item in receipt.evidence},
            {"revision", "acceptance", "source", "target"},
        )

    async def test_unaccepted_stale_and_foreign_acceptance_evidence_is_refused(self):
        cases = (
            ("unaccepted", {"accepted": False}, "acceptance_not_accepted"),
            ("stale", {"generation": 2}, "acceptance_stale"),
            ("foreign", {"candidate_session": "other"}, "acceptance_foreign"),
        )
        for name, changes, code in cases:
            with self.subTest(name):
                submission_id = f"{name}-submission"
                await self.dispatch(submission_id, state="blocked" if name == "unaccepted" else "accepted")
                scope = await self.seed(
                    graph(contract(outputs=[], evidence=[{"kind": "acceptance"}])),
                    turn_id=f"{name}-turn", session_id=f"{name}-session",
                    goal=self.goal(session_id=f"{name}-session", submission_id=submission_id, **changes),
                )
                await self.complete(scope, NodeResult(outcome="done", summary="Claimed"))
                receipt = await self.receipt(f"{name}-turn")
                self.assertIn(code, {item.code for item in receipt.reasons})
                self.assertEqual(await self.run_state(f"{name}-turn"), "blocked")

    async def test_one_engine_expresses_mr_only_external_and_deploy_outcomes(self):
        runtime = RuntimeRequirement(target="grant:git", artifact_id="image", source_sha=SHA)
        cases = (
            ("mr", contract(
                outputs=[{"name": "merge_request", "type": "string"}],
                predicate="len(outputs['merge_request']) > 0",
                evidence=[{"kind": "source"}],
            ), {"merge_request": "https://gitlab.example/mr/1"}, "source", None),
            ("external", contract(
                outputs=[], evidence=[{"kind": "acceptance"}],
                predicate="evidence['acceptance']['accepted'] == True",
            ), {}, "source", None),
            ("deploy", contract(
                outputs=[{"name": "deployed_sha", "type": "string"}],
                evidence=[{"kind": "target"}],
                predicate="outputs['deployed_sha'] == evidence['target']['source_sha']",
            ), {"deployed_sha": SHA}, "runtime", runtime),
        )
        for name, definition, data, phase, requirement in cases:
            with self.subTest(name):
                submission_id = f"{name}-submission"
                await self.dispatch(submission_id)
                session_id = f"{name}-session"
                scope = await self.seed(
                    graph(definition, node_outputs=("report", "merge_request", "deployed_sha")),
                    turn_id=f"{name}-turn", session_id=session_id,
                    goal=self.goal(session_id=session_id, submission_id=submission_id,
                                   phase=phase, runtime=requirement),
                )
                await self.complete(scope, NodeResult(outcome="done", summary=name, data=data))
                receipt = await self.receipt(f"{name}-turn")
                self.assertEqual(receipt.state, "satisfied", receipt.reasons)
                self.assertEqual(await self.run_state(f"{name}-turn"), "completed")


class BrowserAssertionVerdictTests(ResultContractHarness, unittest.IsolatedAsyncioTestCase):
    """A sealed browser policy needs the host-recorded verdict, not the model's summary."""

    def browser_goal(self, session_id="session", *, artifacts=None, assertions=None,
                     viewports=None, target_binding=None):
        policy = BrowserAcceptancePolicy(
            target_url="https://example.com/app",
            allowed_origins=("https://example.com",),
            scenario="Open the app and confirm the dashboard.",
            assertions=assertions or (
                BrowserAssertion(kind="url", expected="https://example.com/app"),
                BrowserAssertion(kind="text", expected="Dashboard"),
            ),
            viewports=viewports,
            target_binding=target_binding,
        )
        if artifacts is not None:
            policy = policy.model_copy(update={"artifacts": artifacts})
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=(), allowed_effects=("read",), deadline=None,
            acceptance_phase="research", acceptance_policy=policy,
        )
        return Goal(
            session_id=session_id, owner_id=f"actor-{session_id}", auth_version=1,
            objective=self.security.seal("goal"), status="active", generation=1, model="test",
            grants_key="g", token_budget=None,
            contract_terms=self.security.seal(terms.model_dump_json()),
        )

    async def record_verdict(self, session_id="session", *, assertions=None, passed=True,
                             truncated=False, refusal=None, turn_id="turn",
                             origin="https|example.com|443", width=1280, height=720,
                             url="https://example.com/app", viewport_key=None, target_binding=None):
        from taskonaut.browser_policy import assertion_event_identity

        if assertions is None:
            assertions = [
                {"kind": "url", "expected": "https://example.com/app"},
                {"kind": "text", "expected": "Dashboard"},
            ]
        payload = {
            "version": 1, "turn_id": turn_id, "run_id": "turn", "assertions": assertions,
            "passed": passed, "truncated": truncated, "url": url,
            "origin": origin, "refusal": refusal,
            "viewport": {"width": width, "height": height},
        }
        if target_binding is not None:
            payload["target_binding"] = target_binding
        content = json.dumps(payload, sort_keys=True)
        async with self.sessions.begin() as db:
            db.add(Event(
                session_id=session_id, turn_id=turn_id, kind="browser_assertion",
                identity=assertion_event_identity(session_id, viewport_key),
                content=self.security.seal(content),
            ))

    def artifacts(self, *names):
        media = {"screenshot.png": "image/png", "report.md": "text/markdown", "console.txt": "text/plain"}
        return [Artifact(
            id=f"aa0{index}", session_id="session", turn_id="turn", name=name,
            media_type=media.get(name, "application/octet-stream"),
            digest="d" * 64, content_hash="e" * 64, size=12,
        ) for index, name in enumerate(names)]

    def artifact_ids(self, *names):
        return tuple(f"aa0{index}" for index, _name in enumerate(names))

    async def test_no_host_verdict_refuses_the_model_claimed_pass(self):
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed", data={"assertions_passed": True},
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_not_executed", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")
        self.assertEqual(await self.run_state(), "blocked")

    async def test_host_passed_verdict_with_matching_assertions_is_satisfied(self):
        await self.record_verdict()
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied", receipt.reasons)

    async def test_same_origin_wrong_page_cannot_prove_focus(self):
        target = BrowserAssertion(kind="focused", role="button", expected="Retry")
        await self.record_verdict(assertions=[target.model_dump()], url="https://example.com/other")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(assertions=(target,)), artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_target", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_host_records_focus_and_overflow_at_declared_destination(self):
        goal = self.browser_goal(assertions=(
            BrowserAssertion(kind="url", expected="https://example.com/report"),
            BrowserAssertion(kind="focused", role="button", expected="Retry"),
            BrowserAssertion(kind="horizontal_overflow", expected="0"),
        ))
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=goal, artifacts=self.artifacts("screenshot.png"),
        )
        terms = EngineeringGoalTerms.model_validate_json(self.security.unseal(goal.contract_terms))
        scope.goal_contract = SimpleNamespace(terms=terms)
        scope.root_run_id = scope.turn_id
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed = {"url": "https://example.com/report", "url_truncated": False, "viewport": {"width": 1280, "height": 720},
                    "focused": True, "horizontal_overflow": 0}
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed)):
            await tool.function(SimpleNamespace(deps=scope, workspace=None), tab_id="tab")
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied", receipt.reasons)

    async def test_different_observed_width_cannot_satisfy_owner_viewport(self):
        await self.record_verdict(width=320)
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_viewport", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_a_verdict_from_another_turn_is_stale(self):
        await self.record_verdict(turn_id="earlier-turn")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_stale", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_a_verdict_observed_outside_the_allowed_origins_is_refused(self):
        await self.record_verdict(origin="https|internal.example|443")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_origin", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_owner_required_artifacts_must_be_retained(self):
        from taskonaut.acceptance_contracts import BrowserArtifact

        await self.record_verdict()
        goal = self.browser_goal(artifacts=(
            BrowserArtifact(name="screenshot.png", media_type="image/png"),
            BrowserArtifact(name="report.md", media_type="text/markdown"),
            BrowserArtifact(name="console.txt", media_type="text/plain"),
        ))
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=goal, artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("browser_artifact_missing", {item.code for item in receipt.reasons})
        self.assertIn("console.txt", str(receipt.reasons))
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_owner_required_artifacts_must_match_the_declared_media_type(self):
        from taskonaut.acceptance_contracts import BrowserArtifact

        await self.record_verdict()
        goal = self.browser_goal(artifacts=(
            BrowserArtifact(name="screenshot.png", media_type="image/png"),
            BrowserArtifact(name="report.md", media_type="text/markdown", min_bytes=64),
        ))
        mislabeled = self.artifacts("screenshot.png", "report.md")
        mislabeled[1].media_type = "text/plain"
        mislabeled[1].size = 4
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=goal, artifacts=mislabeled,
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("browser_artifact_mismatch", {item.code for item in receipt.reasons})
        self.assertIn("report.md", str(receipt.reasons))
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_failed_assertions_are_an_app_defect(self):
        await self.record_verdict(passed=False)
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_failed", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "failed")

    async def test_browser_refusal_is_distinct_from_an_app_defect(self):
        await self.record_verdict(passed=False, refusal="This browser command is outside the task's prepared policy.")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("browser_refusal", {item.code for item in receipt.reasons})
        self.assertNotIn("assertion_failed", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_weaker_explicit_assertions_are_a_mismatch(self):
        await self.record_verdict(assertions=[{"kind": "url", "expected": "https://example.com/app"}])
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(), artifacts=self.artifacts("screenshot.png", "report.md"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Claimed",
            artifacts=self.artifact_ids("screenshot.png", "report.md"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_mismatch", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "failed")

    async def test_multi_viewport_requires_passing_verdict_for_every_viewport_and_target_binding(self):
        from taskonaut.acceptance_contracts import BrowserTargetBinding, BrowserViewport

        desktop = BrowserViewport(width=1280, height=720)
        narrow = BrowserViewport(width=320, height=800)
        binding = BrowserTargetBinding(
            source_sha="a" * 40, deployment_target="staging-web", deployment_generation=3,
        )
        goal = self.browser_goal(viewports=(desktop, narrow), target_binding=binding)
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=goal, artifacts=self.artifacts("screenshot.png"),
        )
        terms = EngineeringGoalTerms.model_validate_json(self.security.unseal(goal.contract_terms))
        scope.goal_contract = SimpleNamespace(terms=terms)
        scope.root_run_id = scope.turn_id
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed_desktop = {
            "url": "https://example.com/app", "url_truncated": False,
            "snapshot": "Dashboard", "snapshot_truncated": False,
            "viewport": desktop.model_dump(),
        }
        observed_narrow = {**observed_desktop, "viewport": narrow.model_dump()}
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed_desktop)) as inspect:
            await tool.function(SimpleNamespace(deps=scope, workspace=None), tab_id="tab")
            inspect.return_value = observed_narrow
            await tool.function(SimpleNamespace(deps=scope, workspace=None), tab_id="tab")
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified both viewports", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertEqual(receipt.state, "satisfied", receipt.reasons)

    async def test_multi_viewport_missing_one_viewport_is_unsatisfied(self):
        from taskonaut.acceptance_contracts import BrowserViewport

        desktop = BrowserViewport(width=1280, height=720)
        narrow = BrowserViewport(width=320, height=800)
        await self.record_verdict(width=1280, height=720, viewport_key="1280x720")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(viewports=(desktop, narrow)),
            artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified desktop only", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_viewport", {item.code for item in receipt.reasons})
        self.assertIn("320x800", str(receipt.reasons))
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_multi_viewport_stale_second_viewport_is_unsatisfied(self):
        from taskonaut.acceptance_contracts import BrowserViewport

        desktop = BrowserViewport(width=1280, height=720)
        narrow = BrowserViewport(width=320, height=800)
        await self.record_verdict(width=1280, height=720, viewport_key="1280x720", turn_id="turn")
        await self.record_verdict(width=320, height=800, viewport_key="320x800", turn_id="earlier-turn")
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(viewports=(desktop, narrow)),
            artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_stale", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "unsatisfied")

    async def test_multi_viewport_one_failing_viewport_is_failed(self):
        from taskonaut.acceptance_contracts import BrowserViewport

        desktop = BrowserViewport(width=1280, height=720)
        narrow = BrowserViewport(width=320, height=800)
        await self.record_verdict(width=1280, height=720, viewport_key="1280x720", passed=True)
        await self.record_verdict(width=320, height=800, viewport_key="320x800", passed=False)
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(viewports=(desktop, narrow)),
            artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_failed", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "failed")

    async def test_target_binding_mismatch_or_absence_fails_result(self):
        from taskonaut.acceptance_contracts import BrowserTargetBinding

        binding = BrowserTargetBinding(
            source_sha="a" * 40, deployment_target="staging-web", deployment_generation=3,
        )
        await self.record_verdict(target_binding={
            "source_sha": "b" * 40, "deployment_target": "staging-web", "deployment_generation": 3,
        })
        scope = await self.seed(
            graph(contract(outputs=[], evidence=[{"kind": "revision"}])),
            goal=self.browser_goal(target_binding=binding),
            artifacts=self.artifacts("screenshot.png"),
        )
        await self.complete(scope, NodeResult(
            outcome="done", summary="Verified", artifacts=self.artifact_ids("screenshot.png"),
        ))
        receipt = await self.receipt()
        self.assertIn("assertion_target_binding", {item.code for item in receipt.reasons})
        self.assertEqual(receipt.state, "failed")
