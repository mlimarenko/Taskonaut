"""Tests for stacked GitLab merge request fencing and lineage metadata."""

import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_terminal_delivery_product as _tdp
from app.connector_outcomes import ConnectorObservation
from native.tests.asyncio_debug import configure_loop_debug
from native.tests.test_gitlab_account_authority import AccountAuthorityFixture
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select

from taskonaut.agent_graph_contracts import NodeResult
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
)
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.models import Effect, Event, Session, Turn
from taskonaut.target_claim_models import TargetClaim
from taskonaut.target_claims import inputs_digest


class StackedMergeRequestTests(unittest.IsolatedAsyncioTestCase):
    tracker_parameters = None
    publish_delivery = _tdp.TerminalDeliveryProductTests.publish_delivery

    async def asyncSetUp(self):
        configure_loop_debug()
        await AccountAuthorityFixture.asyncSetUp(self)

    async def _prepare_delivery_child(self):
        objects, reference, _target_id = await self.publish_delivery()
        actor = await self.database.user("actor")
        session = await self.database.create_session(actor, NewSession(visibility="private"))
        root = await self.database.submit(
            actor, session.id,
            NewMessage(
                prompt="Plan stacked task", request_key="root-stacked", graph=reference,
            ),
            chat_launch=True,
        )
        async with self.database.sessions.begin() as db:
            row = await db.get(Session, session.id)
            row.active_turn, row.status = root.id, "queued"
            (await db.get(Turn, root.id)).status = "starting"
        root_prepared = await self.database.prepare(root.id)

        async def visit(ordinal):
            return await self.database.graphs.begin(
                await self.database.prepare(root.id, root_visit=ordinal), objects,
            )

        async def settle(prepared, result):
            conversation = ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=prepared.scope.conversation_id),
            ).decode()
            await self.database.graphs.complete(prepared.scope, result, conversation, objects)

        author = await visit(1)
        await settle(author, NodeResult(outcome="ready", summary="Plan", data={"plan": "Stacked plan"}))
        frontier = await self.database.graphs.frontier(root.id, objects)
        self.assertEqual(frontier.ready_visits, (2, 3))
        for ordinal in (2, 3):
            review = await visit(ordinal)
            from taskonaut.agent_graph_evidence import decider_gate, record_decision, subject_version
            async with self.database.sessions.begin() as db:
                await self.database.authorize_scope(review.scope, db=db)
                _, definition, _ = await self.database.graphs.definition_for(db, review.scope.turn_id)
                gate = decider_gate(definition, review.scope.graph.node_id)
                version = await subject_version(db, self.database, review.scope, definition, gate)
                await record_decision(
                    db, self.database, review.scope, definition, gate, version, "accepted", "Reviewed.",
                )
            await settle(review, NodeResult(outcome="done", summary="Reviewed"))
        frontier = await self.database.graphs.frontier(root.id, objects)
        gate = await visit(frontier.ready_visits[0])
        result = await self.database.graphs.execute_evidence_gate(gate.scope, root.id)
        self.assertEqual(result.outcome, "approved")
        await settle(gate, result)
        self.assertEqual((await self.database.graphs.frontier(root.id, objects)).status, "completed")
        from dataclasses import replace
        root_scope = replace(root_prepared.scope, graph=gate.scope.graph)
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=root_scope.conversation_id),
        ).decode()
        self.assertTrue(await self.database.save_result(
            root_scope, conversation=conversation, output="Approved", workspace=None, usage={},
        ))
        from taskonaut.agent_graph_runtime import terminal_delivery
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=self.database)):
            child_id = await terminal_delivery(root.id)
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, child_id)
        prepared = await self.database.prepare(child_id)
        token = hashlib.sha256(f"{root.id}:{child_id}".encode()).hexdigest()
        return root, prepared.scope, prepared.scope.grants[0], token

    async def _seed_commit_effect(
        self, scope, grant, *, effect_id: str, branch: str, start_sha: str, commit_sha: str,
        file_path: str, reserve_token: str | None = None,
    ):
        args = {
            "project_id": "9876",
            "branch": branch,
            "start_sha": start_sha,
            "commit_message": f"Commit {file_path}",
            "actions": [{"action": "create", "file_path": file_path, "content": f"content-{file_path}"}],
        }
        tool_name = f"gitlab_{grant.id[:8]}_create_commit"
        fingerprint = hashlib.sha256(
            f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        ack = {
            "id": commit_sha,
            "project_id": "9876",
            "branch": branch,
            "start_sha": start_sha,
            "parent_ids": [start_sha],
            "message": args["commit_message"],
        }
        payload = {
            "branch": branch,
            "start_sha": start_sha,
            "commit_message": args["commit_message"],
            "actions": args["actions"],
            "force": False,
        }
        binding = ConnectorBinding(
            scope=scope,
            operation="gitlab_create_commit",
            grant_id=grant.id,
            run_id=scope.root_run_id,
            call_id=effect_id,
            input_id=None,
        )
        evidence = ConnectorEvidence(
            binding=binding,
            requester_auth_version=1,
            requester_role="member",
            phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                method="POST",
                path="/projects/9876/repository/commits",
                payload=payload,
                before=None,
                desired={"project_id": "9876", "branch": branch, "start_sha": start_sha},
                claimed_at="2026-01-01T00:00:01+00:00",
            ),
            observations=[ConnectorObservation(
                outcome="confirmed",
                basis="acknowledged_identity",
                observed_at="2026-01-01T00:00:02+00:00",
            )],
            acknowledgement=ack,
            readbacks=[ack],
        )
        async with self.database.sessions.begin() as db:
            row = Effect(
                id=effect_id,
                session_id=scope.session_id,
                turn_id=scope.turn_id,
                actor_id=scope.actor_id,
                tool_name=tool_name,
                arguments=self.database.security.seal(args),
                fingerprint=fingerprint,
                state="confirmed",
                resolution=self.database.security.seal(evidence.model_dump(mode="json")),
            )
            db.add(row)
            if reserve_token is not None:
                target = f"grant:terminal-delivery:{reserve_token}:commit:base:{start_sha}"
                digest = inputs_digest("gitlab_create_commit", args, grant_id=grant.id)
                db.add(TargetClaim(
                    target=target,
                    epoch=1,
                    actor_id=scope.actor_id,
                    session_id=scope.session_id,
                    turn_id=scope.turn_id,
                    intent="gitlab_create_commit",
                    effect="write",
                    digests=json.dumps([{"effect": "write", "digest": digest}]),
                    policy_generation=scope.goal_generation or 0,
                    policy_key=scope.grants_key,
                    state="remediation_held",
                    expires_at=0,
                ))

    async def _seed_mr_effect(
        self, scope, grant, *, effect_id: str, source_branch: str, target_branch: str,
        mr_id: int, iid: int, source_sha: str,
    ):
        args = {
            "project_id": "9876",
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": f"MR {iid}",
            "description": "Stacked layer",
        }
        tool_name = f"gitlab_{grant.id[:8]}_create_merge_request"
        fingerprint = hashlib.sha256(
            f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        ack = {
            "id": mr_id,
            "iid": iid,
            "project_id": 9876,
            "source_branch": source_branch,
            "target_branch": target_branch,
            "source_sha": source_sha,
        }
        binding = ConnectorBinding(
            scope=scope,
            operation="gitlab_create_merge_request",
            grant_id=grant.id,
            run_id=scope.root_run_id,
            call_id=effect_id,
            input_id=None,
        )
        evidence = ConnectorEvidence(
            binding=binding,
            requester_auth_version=1,
            requester_role="member",
            phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                method="POST",
                path="/projects/9876/merge_requests",
                payload=args,
                before=None,
                desired={"project_id": "9876", "source_branch": source_branch, "target_branch": target_branch, "source_sha": source_sha},
                claimed_at="2026-01-01T00:00:01+00:00",
            ),
            observations=[ConnectorObservation(
                outcome="confirmed",
                basis="acknowledged_identity",
                observed_at="2026-01-01T00:00:02+00:00",
            )],
            acknowledgement=ack,
            readbacks=[ack],
        )
        async with self.database.sessions.begin() as db:
            row = Effect(
                id=effect_id,
                session_id=scope.session_id,
                turn_id=scope.turn_id,
                actor_id=scope.actor_id,
                tool_name=tool_name,
                arguments=self.database.security.seal(args),
                fingerprint=fingerprint,
                state="confirmed",
                resolution=self.database.security.seal(evidence.model_dump(mode="json")),
            )
            db.add(row)

    async def test_stacked_mr_chain_lineage_and_refusals(self):
        _root, scope, grant, token = await self._prepare_delivery_child()
        base_sha = "a" * 40
        sha0, sha1, sha2 = "1" * 40, "2" * 40, "3" * 40
        b0, b1, b2 = "taskonaut/layer-0", "taskonaut/layer-1", "taskonaut/layer-2"

        await self._seed_commit_effect(
            scope, grant, effect_id="c0", branch=b0, start_sha=base_sha, commit_sha=sha0,
            file_path="layer0.txt", reserve_token=token,
        )
        await self._seed_commit_effect(
            scope, grant, effect_id="c1", branch=b1, start_sha=sha0, commit_sha=sha1,
            file_path="layer1.txt",
        )
        await self._seed_commit_effect(
            scope, grant, effect_id="c2", branch=b2, start_sha=sha1, commit_sha=sha2,
            file_path="layer2.txt",
        )

        # Before layer 0 MR is confirmed, layer 1 targeting b0 must be refused.
        mr1_args = {
            "project_id": "9876", "source_branch": b1, "target_branch": b0,
            "title": "Layer 1", "description": "Stacked on layer 0",
        }
        with self.assertRaisesRegex(PermissionError, "no confirmed base merge request"):
            await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_merge_request", mr1_args,
            )

        # Single/root MR (ordinal 0) keeps exact legacy fence target.
        mr0_args = {
            "project_id": "9876", "source_branch": b0, "target_branch": "main",
            "title": "Layer 0", "description": "Base layer",
        }
        fence0, commit0 = await self.service.execution.terminal_delivery_fence(
            scope, grant, "gitlab_create_merge_request", mr0_args,
        )
        self.assertEqual(fence0[0], f"grant:terminal-delivery:{token}:mr")
        self.assertEqual(commit0["id"], sha0)

        # Confirm layer 0 MR.
        await self._seed_mr_effect(
            scope, grant, effect_id="mr0", source_branch=b0, target_branch="main",
            mr_id=100, iid=10, source_sha=sha0,
        )

        # Layer 2 cannot skip layer 1 before layer 1 MR is confirmed.
        mr2_skip = {
            "project_id": "9876", "source_branch": b2, "target_branch": b0,
            "title": "Layer 2 bad", "description": "Wrong parent commit",
        }
        with self.assertRaisesRegex(PermissionError, "no confirmed commit branched from the previous layer"):
            await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_merge_request", mr2_skip,
            )

        # Layer 1 MR targeting layer 0's source_branch succeeds and emits gitlab_mr_stack.
        fence1, commit1 = await self.service.execution.terminal_delivery_fence(
            scope, grant, "gitlab_create_merge_request", mr1_args,
        )
        self.assertEqual(fence1[0], f"grant:terminal-delivery:{token}:mr:1")
        self.assertEqual(commit1["id"], sha1)

        # Re-evaluating layer 1 before confirmation is idempotent on gitlab_mr_stack event.
        fence1_again, _ = await self.service.execution.terminal_delivery_fence(
            scope, grant, "gitlab_create_merge_request", mr1_args,
        )
        self.assertEqual(fence1_again[0], f"grant:terminal-delivery:{token}:mr:1")

        # Confirm layer 1 MR.
        await self._seed_mr_effect(
            scope, grant, effect_id="mr1", source_branch=b1, target_branch=b0,
            mr_id=101, iid=11, source_sha=sha1,
        )

        # Re-evaluating already confirmed layer 1 returns exact :mr:1 fence.
        fence1_confirmed, _ = await self.service.execution.terminal_delivery_fence(
            scope, grant, "gitlab_create_merge_request", mr1_args,
        )
        self.assertEqual(fence1_confirmed[0], f"grant:terminal-delivery:{token}:mr:1")

        # Layer 2 targeting old layer 0 is refused because stack tip is now layer 1.
        with self.assertRaisesRegex(PermissionError, "previous confirmed layer branch"):
            await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_merge_request", mr2_skip,
            )

        # Cycle (reusing layer 0 branch) is refused.
        mr_cycle = {
            "project_id": "9876", "source_branch": b0, "target_branch": b1,
            "title": "Cycle", "description": "Bad cycle",
        }
        with self.assertRaisesRegex(PermissionError, "duplicates an existing layer branch"):
            await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_merge_request", mr_cycle,
            )

        # Layer 2 MR targeting layer 1's source_branch succeeds with ordinal 2.
        mr2_args = {
            "project_id": "9876", "source_branch": b2, "target_branch": b1,
            "title": "Layer 2", "description": "Stacked on layer 1",
        }
        fence2, commit2 = await self.service.execution.terminal_delivery_fence(
            scope, grant, "gitlab_create_merge_request", mr2_args,
        )
        self.assertEqual(fence2[0], f"grant:terminal-delivery:{token}:mr:2")
        self.assertEqual(commit2["id"], sha2)

        async with self.database.sessions() as db:
            stack_events = list(await db.scalars(
                select(Event).where(Event.kind == "gitlab_mr_stack").order_by(Event.id),
            ))
        self.assertEqual(len(stack_events), 2)
        lineage1 = json.loads(self.database.security.unseal(stack_events[0].content))
        lineage2 = json.loads(self.database.security.unseal(stack_events[1].content))
        self.assertEqual((lineage1["ordinal"], lineage1["target_branch"], lineage1["parent_mr_iid"]), (1, b0, 10))
        self.assertEqual(len(lineage1["layers"]), 1)
        self.assertEqual((lineage2["ordinal"], lineage2["target_branch"], lineage2["parent_mr_iid"]), (2, b1, 11))
        self.assertEqual([layer["source_branch"] for layer in lineage2["layers"]], [b0, b1])

        # Ambiguous stack (two confirmed MRs targeting b1) fails closed.
        b3 = "taskonaut/layer-2-alt"
        await self._seed_commit_effect(
            scope, grant, effect_id="c3", branch=b3, start_sha=sha1, commit_sha="4" * 40,
            file_path="layer2alt.txt",
        )
        await self._seed_mr_effect(
            scope, grant, effect_id="mr2a", source_branch=b2, target_branch=b1,
            mr_id=102, iid=12, source_sha=sha2,
        )
        await self._seed_mr_effect(
            scope, grant, effect_id="mr2b", source_branch=b3, target_branch=b1,
            mr_id=103, iid=13, source_sha="4" * 40,
        )
        with self.assertRaisesRegex(PermissionError, "Ambiguous stacked merge request lineage"):
            await self.service.execution.terminal_delivery_fence(
                scope, grant, "gitlab_create_merge_request",
                {"project_id": "9876", "source_branch": "taskonaut/layer-3", "target_branch": b2,
                 "title": "Layer 3", "description": "Ambiguous"},
            )
