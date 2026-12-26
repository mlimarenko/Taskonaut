"""Host-only refresh invocation through real effect and target-claim fences."""

import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import quote

import test_gitlab_issue_proof as proof
from app.connector_errors import ConnectorError
from app.integrations.gitlab import REFRESH_OPERATION
from app.integrations.accounts import gitlab_connection
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    DeterministicNode,
    GraphAuthorityPolicy,
    LiteralBinding,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    load_evidence,
)
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import Effect, Turn
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.target_claim_models import TargetClaim
from taskonaut.integrations.targets import connector_claim_target
from taskonaut.target_claims import inputs_digest

PROJECT = proof.PROJECT
IID = proof.IID
MR_ID = proof.MR_ID
SOURCE_SHA = proof.INITIAL
STALE_BASE = proof.BASE
TARGET_SHA = "d" * 40
NEXT_TARGET_SHA = "1" * 40
NEW_SHA = proof.REPAIRED
TREE_SHA = "e" * 40
PROJECT_PATH = "group/project"
TARGET_BRANCH = "main"


def merge_request(description, branch, source_sha, target_branch="main"):
    return {
        "id": MR_ID,
        "iid": IID,
        "project_id": int(PROJECT),
        "source_project_id": int(PROJECT),
        "target_project_id": int(PROJECT),
        "source_branch": branch,
        "target_branch": target_branch,
        "sha": source_sha,
        "state": "opened",
        "draft": False,
        "merge_when_pipeline_succeeds": False,
        "title": "Change title",
        "description": description,
        "updated_at": "2026-12-16T00:00:00Z",
        "diff_refs": {"base_sha": STALE_BASE, "head_sha": source_sha},
    }


class RefreshTransport:
    """GitLab-shaped GET responses around one simulated receive-pack."""

    def __init__(self, description, branch):
        self.description = description
        self.branch = branch
        self.stage = "before"
        self.target_sha = TARGET_SHA
        self.calls = []

    def project(self):
        return {
            "id": int(PROJECT),
            "path_with_namespace": PROJECT_PATH,
            "default_branch": TARGET_BRANCH,
        }

    def source(self):
        return {
            "name": self.branch,
            "protected": False,
            "commit": {"id": SOURCE_SHA if self.stage == "before" else NEW_SHA},
        }

    def target(self):
        return {
            "name": TARGET_BRANCH,
            "protected": True,
            "commit": {"id": self.target_sha},
        }

    def request_merge_request(self):
        return merge_request(
            self.description,
            self.branch,
            SOURCE_SHA if self.stage == "before" else NEW_SHA,
            TARGET_BRANCH,
        )

    def commit(self, sha):
        if sha != NEW_SHA:
            raise AssertionError(sha)
        return {"id": NEW_SHA, "parent_ids": [SOURCE_SHA, self.target_sha]}

    async def request(self, method, path, *, credentials, params=None, json=None,
                      raw=False, max_bytes=2 * 1024 * 1024):
        self.calls.append((method, path, params))
        if method != "GET":
            raise AssertionError((method, path))
        root = "/projects/" + PROJECT
        if path == root:
            return self.project(), ""
        if path == root + "/merge_requests/" + str(IID):
            return self.request_merge_request(), ""
        if path == root + "/repository/branches/" + quote(self.branch, safe=""):
            return self.source(), ""
        if path == root + "/repository/branches/" + TARGET_BRANCH:
            return self.target(), ""
        if path == root + "/repository/commits/" + NEW_SHA:
            return self.commit(NEW_SHA), ""
        if path == root + "/merge_requests":
            if not params or params.get("source_branch") != self.branch:
                raise AssertionError((path, params))
            return [self.request_merge_request()], ""
        raise AssertionError((method, path, params))


class RefreshHostFixture(proof.ProofFixtureBase):
    gitlab_policy: ClassVar[dict] = {**proof.GITLAB_POLICY, "require_approval": False}
    youtrack_policy: ClassVar[dict] = {**proof.YOUTRACK_POLICY, "require_approval": False}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.args = {
            "project_id": PROJECT,
            "iid": IID,
            "mr_id": MR_ID,
            "source_branch": self.branch,
            "target_branch": TARGET_BRANCH,
            "source_sha": SOURCE_SHA,
            "target_sha": TARGET_SHA,
        }
        self.transport = RefreshTransport(self.description, self.branch)
        self.service.connectors.gitlab.transport = self.transport
        self.transport_calls = []
        self.pushes = []
        self.fail_after_claim = False

        async def refresh_source(config, *, project_path, source_branch, target_branch,
                                 source_sha, target_sha, authorize, claim):
            self.transport_calls.append({
                "project_path": project_path,
                "source_branch": source_branch,
                "target_branch": target_branch,
                "source_sha": source_sha,
                "target_sha": target_sha,
            })
            await claim(NEW_SHA, TREE_SHA)
            self.pushes.append((project_path, source_branch, source_sha, target_sha))
            if self.fail_after_claim:
                raise ConnectorError(
                    "Simulated lost acknowledgement after receive-pack.",
                    code="outcome_unknown", dispatched=True,
                )
            self.transport.stage = "after"
            return NEW_SHA, TREE_SHA

        self.refresh_source_patch = patch("app.integrations.gitlab_refresh.refresh_source", refresh_source)
        self.refresh_source_patch.start()
        self.addCleanup(self.refresh_source_patch.stop)
        await self.configure_refresh_scope()

    async def configure_refresh_scope(self):
        grant = self.gitlab_grant
        policy = DeliveryAcceptancePolicy(
            grant_id=grant.id, project_id=PROJECT, target_branch=TARGET_BRANCH,
        )
        terms = EngineeringGoalTerms(
            version=1,
            allowed_targets=(f"grant:{grant.id}",),
            allowed_effects=("read", "write", "publish"),
            deadline=datetime.now(UTC) + timedelta(minutes=10),
            acceptance_phase="source",
            acceptance_policy=policy,
        )
        self.snapshot = GoalContractSnapshot(
            generation=1, session_id=self.scope.session_id,
            objective="Ship the refreshed change.", terms=terms,
        )
        node = DeterministicNode(
            id="refresh",
            label="Refresh",
            operation=REFRESH_OPERATION,
            grant_id=grant.id,
            inputs={k: LiteralBinding(value=v) for k, v in self.args.items()},
            outputs=("project_id", "iid", "mr_id", "source_branch", "target_branch",
                     "source_sha", "target_sha", "sha", "tree_sha", "target_current",
                     "project_path", "parent_ids", "failure_reason"),
            outcomes=("success", "failure"), error_outcome="failure",
        )
        self.definition = AgentGraphDefinition(
            id="refresh-graph",
            name="Refresh graph",
            entry_node_id="refresh",
            nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="refresh", on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(self.definition)
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=1, source_turn_id="root",
                objective=self.security.seal(self.snapshot.objective), status="active",
                generation=1, model="test",
                connections=json.dumps([item.id for item in self.live_grants]),
                grants_key=self.scope.grants_key,
                contract_terms=self.security.seal(terms.model_dump_json()),
            ))
            db.add(GoalTurn(
                turn_id="reader", session_id="session", generation=1,
                contract_snapshot=self.security.seal(self.snapshot.model_dump_json()),
            ))
            db.add(AgentGraphAdmission(
                turn_id="reader", root_turn_id="reader", graph_id=self.definition.id,
                revision=1, revision_digest="a" * 64,
                manifest=self.definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(self.definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(
                turn_id="reader", node_id="refresh", visit=1, transitions=0, state="active",
            ))
            db.add(AgentGraphVisit(
                turn_id="reader", ordinal=1, node_id="refresh",
                started_at=datetime.now(UTC).isoformat(),
            ))
        scope = replace(self.scope, goal_contract=self.snapshot, goal_generation=1)
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "reader")
        scope = replace(scope, graph=binding)
        authority_policy = GraphAuthorityPolicy(
            models=(),
            tools=(REFRESH_OPERATION,),
            grants=(grant.id,),
            capability_pins=graphs.capability_pins((REFRESH_OPERATION,)),
            deadline=datetime.now(UTC) + timedelta(minutes=5),
            visits=32,
            transitions=32,
            model_steps=16,
            inference_requests=16,
            tool_calls=16,
            output_bytes=1048576,
        )
        authority_id = graphs.root_authority_identity("reader")
        async with self.database.sessions.begin() as db:
            digest = await graphs._authority_scope_digest(db, scope)
            db.add(AgentGraphAuthority(
                id=authority_id, root_turn_id="reader", parent_id=None, child_key="root",
                scope_digest=digest, manifest_digest=binding.manifest_digest,
                policy=authority_policy.model_dump_json(),
            ))
        self.scope = replace(scope, authority_id=authority_id)
        await self.seed_proof()
        await self.seed_claim(scope=self.scope, comment_id="7-20")

    def invocation(self, arguments, *, call_id=None):
        return HostInvocation(
            run_id=self.scope.root_run_id,
            call_id=call_id or f"visit_{self.scope.graph.visit}",
            input_id="reader",
            tool_name=scoped_operation_name("gitlab", self.gitlab_grant.id, REFRESH_OPERATION),
            arguments=arguments,
        )

    async def reserve_host(self, arguments):
        identity = f"{self.scope.graph.run_id}:visit:{self.scope.graph.visit}"
        raw = json.dumps(
            [REFRESH_OPERATION, self.gitlab_grant.id, arguments],
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
        async with self.database.sessions.begin() as db:
            await self.database.graphs.reserve(
                db, self.scope, "tool", identity, fingerprint=raw,
            )
            await self.database.graphs.reserve(
                db, self.scope, "output", identity + ":output", fingerprint=raw, units=262144,
            )

    async def advance_visit(self):
        async with self.database.sessions.begin() as db:
            run = await db.get(AgentGraphRun, "reader")
            assert run is not None
            run.visit += 1
            db.add(AgentGraphVisit(
                turn_id="reader", ordinal=run.visit, node_id="refresh",
                started_at=datetime.now(UTC).isoformat(),
            ))
        async with self.database.sessions() as db:
            binding, _ = await self.database.graphs.binding(db, "reader")
        self.scope = replace(self.scope, graph=binding)

    def source_fence_target(self, arguments):
        config = gitlab_connection({
            "base_url": "https://gitlab.example", "account_scope": "full", "token": "token",
        })
        identity = [
            config.endpoint_identity, arguments["project_id"],
            arguments["source_branch"], arguments["source_sha"],
        ]
        digest = hashlib.sha256(
            json.dumps(identity, separators=(",", ":")).encode(),
        ).hexdigest()
        return f"grant:gitlab-refresh/{digest}"

    async def target_claim(self, target):
        async with self.database.sessions() as db:
            return await db.get(TargetClaim, target)

    async def refresh_effect(self, arguments, *, call_id=None):
        host = self.invocation(arguments, call_id=call_id)
        binding = ConnectorBinding(
            scope=self.scope, operation=REFRESH_OPERATION, grant_id=self.gitlab_grant.id,
            run_id=host.run_id, call_id=host.call_id, input_id=host.input_id,
        )
        async with self.database.sessions() as db:
            row = await db.get(Effect, binding.effect_id())
        return row, binding

    async def refresh_effects(self):
        name = scoped_operation_name("gitlab", self.gitlab_grant.id, REFRESH_OPERATION)
        async with self.database.sessions() as db:
            return list(await db.scalars(select(Effect).where(Effect.tool_name == name)))


class RefreshHostTests(RefreshHostFixture):
    async def dispatch(self):
        with patch("taskonaut.runtime.current") as runtime:
            runtime.return_value.product_connections = self.service
            return await self.database.graphs.execute_deterministic(self.scope, "reader")

    async def test_stale_target_hands_off_only_proven_refusal(self):
        self.transport.target_sha = NEXT_TARGET_SHA
        output = await self.dispatch()
        self.assertEqual(output.outcome, "failure")
        self.assertEqual(output.data, {"failure_reason": "stale_target"})
        self.assertNotIn(NEXT_TARGET_SHA, output.summary)
        row, _ = await self.refresh_effect(self.args)
        self.assertEqual(row.state, "not_dispatched")
        self.assertEqual(self.transport_calls, [])
        self.assertEqual(self.pushes, [])

    async def test_unverified_origin_refuses_before_dispatch(self):
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "root")
            assert root is not None
            root.status = "stopped"
            root.result_accepted = None
        output = await self.dispatch()
        self.assertEqual(output.outcome, "failure")
        self.assertEqual(output.data, {"failure_reason": "unverified_origin"})
        row, _ = await self.refresh_effect(self.args)
        self.assertEqual(row.state, "not_dispatched")
        self.assertEqual(self.transport_calls, [])
        self.assertEqual(self.pushes, [])

    async def test_stopped_origin_allows_current_reservation_in_original_session(self):
        await self.stop_after_publication()
        self.assertEqual((await self.dispatch()).outcome, "success")
        self.assertEqual(len(self.pushes), 1)

    async def test_stopped_origin_refuses_concurrent_reservation_in_same_turn(self):
        await self.stop_after_publication()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="other-write", session_id="session", turn_id="reader", actor_id="actor",
                tool_name="write", arguments=self.security.seal("{}"), fingerprint="f" * 64, state="pending",
            ))
        with self.assertRaises(ConnectorError) as refused:
            await proof.require_refresh_origin(
                self.database, self.scope, self.gitlab_grant, self.args, self.merge_request(),
                current_effect_id="reserved-refresh",
            )
        self.assertEqual(refused.exception.code, "unverified_origin")
        self.assertEqual(self.transport_calls, [])
        self.assertEqual(self.pushes, [])

    async def test_deterministic_host_invocation_uses_branch_claim_and_permanent_source_fence(self):
        output = await self.dispatch()
        self.assertEqual(output.outcome, "success")
        result = output.data
        expected = {
            **self.args, "sha": NEW_SHA, "tree_sha": TREE_SHA,
            "target_current": True, "parent_ids": [SOURCE_SHA, TARGET_SHA],
            "project_path": PROJECT_PATH,
        }
        self.assertEqual(result, {**expected, "failure_reason": None})
        self.assertEqual(len(self.transport_calls), 1)
        self.assertEqual(len(self.pushes), 1)
        self.assertTrue(all(method == "GET" for method, _path, _params in self.transport.calls))

        branch_target = connector_claim_target(
            REFRESH_OPERATION, self.args, grant_id=self.gitlab_grant.id, provider="gitlab",
        )
        self.assertEqual(
            branch_target,
            connector_claim_target(
                "gitlab_create_commit",
                {"project_id": PROJECT, "branch": self.branch},
                grant_id=self.gitlab_grant.id, provider="gitlab",
            ),
        )
        fence_target = self.source_fence_target(self.args)
        self.assertEqual(
            fence_target,
            self.source_fence_target({**self.args, "target_sha": NEXT_TARGET_SHA}),
        )
        branch_claim = await self.target_claim(branch_target)
        permanent = await self.target_claim(fence_target)
        assert branch_claim is not None and permanent is not None
        self.assertEqual((branch_claim.state, branch_claim.effect), ("claimed", "write"))
        self.assertIn(
            {"effect": "write", "digest": inputs_digest(
                REFRESH_OPERATION, self.args, grant_id=self.gitlab_grant.id,
            )},
            json.loads(branch_claim.digests),
        )
        self.assertEqual((permanent.state, permanent.effect, permanent.intent),
                         ("remediation_held", "write", REFRESH_OPERATION))

        row, binding = await self.refresh_effect(self.args)
        assert row is not None
        evidence = load_evidence(self.database, row)
        self.assertEqual((row.state, evidence.phase), ("confirmed", "dispatch_claimed"))
        self.assertEqual(evidence.dispatch.claim_targets, (branch_target,))
        self.assertEqual(evidence.dispatch.method, "POST")
        self.assertEqual(evidence.dispatch.path, f"/{PROJECT_PATH}.git/git-receive-pack")
        self.assertEqual(evidence.dispatch.payload, {
            **self.args, "sha": NEW_SHA, "tree_sha": TREE_SHA,
        })
        self.assertEqual(evidence.dispatch.desired, evidence.dispatch.payload)
        self.assertEqual(evidence.acknowledgement, evidence.dispatch.payload)
        self.assertEqual(evidence.readbacks[-1], expected)
        self.assertEqual(evidence.host_result, {"value": expected})
        self.assertEqual(evidence.binding, binding)

    async def test_model_call_and_foreign_host_identity_are_rejected_before_provider(self):
        with self.assertRaisesRegex(PermissionError, "deterministic host binding"):
            await self.service.execution.tool(
                self.scope, self.gitlab_grant, REFRESH_OPERATION, self.args, ctx=object(),
            )
        foreign = self.invocation(self.args, call_id=f"wait_{self.scope.graph.visit}_1")
        with self.assertRaises(PermissionError):
            await self.service.execution.tool(
                self.scope, self.gitlab_grant, REFRESH_OPERATION, self.args,
                host_invocation=foreign,
            )
        self.assertEqual(self.transport_calls, [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(await self.refresh_effects(), [])

    async def test_ambiguous_acknowledgement_and_changed_target_sha_never_push_again(self):
        self.fail_after_claim = True
        await self.reserve_host(self.args)
        with self.assertRaises(ToolFailed):
            await self.service.execution.tool(
                self.scope, self.gitlab_grant, REFRESH_OPERATION, self.args,
                host_invocation=self.invocation(self.args),
            )
        self.assertEqual(len(self.pushes), 1)
        first_row, _ = await self.refresh_effect(self.args)
        assert first_row is not None
        first = load_evidence(self.database, first_row)
        self.assertEqual((first_row.state, first.phase, first.observations[-1].outcome),
                         ("pending", "dispatch_claimed", "unknown"))
        self.assertIsNone(first.acknowledgement)
        fence_target = self.source_fence_target(self.args)
        permanent = await self.target_claim(fence_target)
        assert permanent is not None
        self.assertEqual(permanent.state, "remediation_held")

        # Remove only the session-wide pending-effect barrier so this attempt
        # reaches the permanent source-head fence itself.
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, first_row.id)
            assert row is not None
            row.state = "failed"
            row.settled_at = datetime.now(UTC).isoformat()

        changed_args = {**self.args, "target_sha": NEXT_TARGET_SHA}
        self.transport.target_sha = NEXT_TARGET_SHA
        await self.advance_visit()
        await self.reserve_host(changed_args)
        with self.assertRaisesRegex(ToolFailed, "already reserved"):
            await self.service.execution.tool(
                self.scope, self.gitlab_grant, REFRESH_OPERATION, changed_args,
                host_invocation=self.invocation(changed_args),
            )
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(
            self.source_fence_target(self.args),
            self.source_fence_target(changed_args),
        )
        again = await self.target_claim(fence_target)
        assert again is not None
        self.assertEqual((again.epoch, again.state, again.turn_id),
                         (permanent.epoch, "remediation_held", permanent.turn_id))
        second_row, _ = await self.refresh_effect(changed_args)
        assert second_row is not None
        second = load_evidence(self.database, second_row)
        self.assertEqual((second_row.state, second.phase, second.dispatch), ("pending", "reserved", None))


if __name__ == "__main__":
    unittest.main()
