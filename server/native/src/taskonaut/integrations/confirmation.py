"""Confirmation and reconciliation of retained provider receipts."""

import hashlib
import json
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from app.connector_errors import ConnectorError
from app.integrations.gitlab import REFRESH_OPERATION
from app.integrations.youtrack import (
    CLAIM_OPERATION,
    CLOSE_DUPLICATE_OPERATION,
    SETTLE_OPERATION,
    STOP_OPERATION,
)
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed

from ..connections import scoped_operation_name
from ..connector_effects import OPERATIONS, ConnectorBinding, ConnectorEffect, ConnectorEvidence

if TYPE_CHECKING:
    from ..contracts import Grant, RunScope
    from ..product_connector_execution import HostInvocation


CONFIRMED_RESULT_UNAVAILABLE = "The confirmed connector result is unavailable and will not be repeated."

def recover_comment_result(evidence: ConnectorEvidence, arguments: dict[str, Any],
                           confirmed_issue: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Rebuild the one comment result from a proven dispatch, acknowledgement and exact readback."""
    from app.integrations.youtrack import comment_result, scoped_comment

    dispatch = evidence.dispatch
    issue_id, text = arguments.get("issue_id"), arguments.get("text")
    if (evidence.phase != "dispatch_claimed" or dispatch is None or dispatch.method != "POST"
            or not isinstance(issue_id, str) or not isinstance(text, str)):
        return None
    desired = {"text": text}
    if (dispatch.path != f"issues/{issue_id}/comments"
            or dispatch.payload != desired or dispatch.desired != desired):
        return None
    before = dispatch.before
    if (not isinstance(before, dict) or before.get("id") != issue_id
            or not isinstance(before.get("idReadable"), str)
            or not isinstance(before.get("project"), dict)
            or not isinstance(before["project"].get("id"), str)):
        return None
    if confirmed_issue is not None and (
        confirmed_issue.get("issue_id") != issue_id
        or confirmed_issue.get("id_readable") != before["idReadable"]
        or (confirmed_issue.get("project") or {}).get("id") != before["project"]["id"]
    ):
        return None
    if len(evidence.observations) != len(evidence.readbacks):
        return None
    confirmed = [readback for observation, readback in zip(evidence.observations, evidence.readbacks)
                 if observation.outcome == "confirmed"]
    if len(confirmed) != 1:
        return None
    try:
        comment = scoped_comment(confirmed[0])
        acknowledgement = scoped_comment(evidence.acknowledgement)
    except ConnectorError:
        return None
    if (comment["text"] != text or acknowledgement["text"] != text
            or acknowledgement["id"] != comment["id"]):
        return None
    issue = {"id": issue_id, "idReadable": before["idReadable"],
             "project": {"id": before["project"]["id"]}}
    return comment_result(issue, comment)


class ConfirmationReconciliation:
    connections: Any

    if TYPE_CHECKING:
        async def _authorize(self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
                             input_id: str, host: HostInvocation | None, effect: ConnectorEffect | None,
                             ctx: RunContext[RunScope] | None = None, *, claim: bool = True,
                             ) -> dict[str, Any] | None: ...
        def _host_request(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any],
                          host: HostInvocation) -> tuple[str, dict[str, Any]]: ...
        async def _check_reserved_output(self, scope: RunScope, host_invocation: HostInvocation | None,
                                         value: Any, ctx: RunContext[RunScope] | None = None) -> None: ...

    async def _blocked_goal_binding(
        self, db: Any, scope: RunScope, root: Any, actor: Any,
    ) -> Any:
        """Verify the strictly bound, owner-authored blocked goal for this root."""
        from ..goal_models import Goal, GoalTurn

        database = self.connections.database
        goal = await db.get(Goal, scope.session_id)
        binding = await db.get(GoalTurn, root.id)
        if (root.session_id != scope.session_id or root.actor_id != actor.id
                or goal is None or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
                or goal.source_turn_id != root.id or goal.status != "blocked"
                or binding is None or binding.session_id != scope.session_id
                or binding.generation != goal.generation
                or database.goals.contract(goal) is None):
            raise PermissionError("The original goal is not a blocked owner-authored root.")
        if binding.generated is not False:
            from .delivery_review_return import repair_pin

            if not await repair_pin(database, db, root):
                raise PermissionError("The blocked generated goal is not an admitted repair.")
        return goal

    async def _blocked_root_claim(
        self, db: Any, scope: RunScope, root: Any, actor: Any, current_effect_id: str | None,
        *, live: bool = False,
    ) -> None:
        """Require verified blocked provenance for this exact original goal."""
        from sqlalchemy import select

        from ..acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
        from ..acceptance_service import identity
        from ..models import Effect, Session, Turn

        database = self.connections.database
        acceptance = database.acceptance
        if root.status != "completed" or root.result_accepted is not True or not root.result_fingerprint:
            raise PermissionError("The original goal is not a blocked owner-authored root.")
        goal = await self._blocked_goal_binding(db, scope, root, actor)
        rows = list(await db.scalars(select(AcceptanceSubmission).where(
            AcceptanceSubmission.session_id == scope.session_id,
            AcceptanceSubmission.generation == goal.generation,
        )))
        if not rows and goal.acceptance_summary is None:
            await self._pre_submission_blocked_claim(db, scope, root, current_effect_id)
            return
        if not goal.acceptance_summary or len(rows) != 1 or rows[0].turn_id != root.id:
            raise PermissionError("The original goal has no unambiguous submission.")
        row, value = await acceptance.load(db, rows[0].id)
        if await db.scalar(select(AcceptanceDispatch.submission_id).join(
            AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceDispatch.submission_id,
        ).where(
            AcceptanceSubmission.session_id == scope.session_id,
            AcceptanceDispatch.submission_id != row.id,
            AcceptanceDispatch.state.not_in(("blocked", "accepted", "obsolete")),
        ).limit(1)):
            raise PermissionError("Another acceptance dispatch is still pending.")
        final = await acceptance.final(db, row.id)
        dispatch = await db.get(AcceptanceDispatch, row.id)
        contract = value.scope.goal_contract
        if (value.scope.actor_id != actor.id or value.scope.session_id != scope.session_id
                or value.scope.turn_id != root.id or value.scope.visibility != "private"
                or value.scope.goal_generation != goal.generation or contract is None
                or contract.generation != goal.generation or contract.session_id != scope.session_id
                or database.goals.contract(goal) != contract
                or final is None or final.pending or final.outcome not in {"blocked", "failed"}
                or final.submission_id != row.id or final.candidate != value.candidate
                or not await acceptance.matches_final_summary(db, final)
                or dispatch is None or dispatch.state != "blocked"
                or json.loads(dispatch.summary) != final.model_dump(mode="json")
                or json.loads(database.security.unseal(goal.acceptance_summary)) != final.model_dump(mode="json")):
            raise PermissionError("The original goal has no matching final blocked review decision.")
        gaps = {gap.code for gap in final.gaps}
        reviewer = dispatch.reviewer_session_id
        reviewer_turn = await db.get(Turn, dispatch.reviewer_turn_id) if dispatch.reviewer_turn_id else None
        reviewer_session = await db.get(Session, reviewer) if reviewer else None
        if (not reviewer or reviewer == scope.session_id or reviewer in {i.session_id for i in value.implementers}
                or reviewer_turn is None or reviewer_turn.session_id != reviewer
                or reviewer_turn.actor_id != actor.id or reviewer_session is None
                or reviewer_session.owner_id != actor.id or reviewer_session.visibility != "private"):
            raise PermissionError("The assigned independent reviewer is unavailable.")
        if "review_changes_requested" in gaps:
            if any(gap.category in {"evidence_pending", "identity_mismatch", "infrastructure", "superseded"}
                   for gap in final.gaps):
                raise PermissionError("The rejected decision contains unresolved or conflicting evidence.")
            origin = await db.get(AcceptanceRecord, identity(row.id, "origin", root.id))
            if origin is None or json.loads(await acceptance.objects.get(origin.object_id)) != {
                "candidate": value.candidate.model_dump(mode="json"), "input_id": row.input_id,
                "answer_fingerprint": root.result_fingerprint,
                "implementers": [item.model_dump() for item in value.implementers],
            }:
                raise PermissionError("The original submission receipt does not match the root.")
            review, opinion, fingerprint = await acceptance.assigned_review(db, row.id)
            saved = await db.get(AcceptanceRecord, identity(row.id, "review", reviewer))
            if (review.reviewer.session_id != reviewer or review.reviewer.principal_id != f"agent:{reviewer}"
                    or review.outcome != "changes_requested" or opinion.outcome != "changes_requested"
                    or review.candidate != final.candidate or review.receipt_id not in final.receipt_references
                    or review.judgments != final.review_judgments or saved is None
                    or json.loads(await acceptance.objects.get(saved.object_id)) != {
                        "receipt": review.model_dump(mode="json"), "answer_fingerprint": fingerprint,
                    }):
                raise PermissionError("The independent review does not match the refusal.")
        elif gaps == {"acceptance_infrastructure_failed"}:
            from ..delegation_models import DelegatedSession

            if reviewer_turn.status == "completed":
                from ..refusal_history import refusal_proof

                saved = await db.get(AcceptanceRecord, identity(row.id, "refusal_history", "release"))
                if saved is None:
                    raise PermissionError("The verified refusal history is unavailable.")
                raw = await acceptance.objects.get(saved.object_id)
                proof = json.loads(raw)
                current = await refusal_proof(
                    database, db, row.id, proof["root_answer"], proof["reviewer_answer"],
                )
                if raw != acceptance.record_bytes(current):
                    raise PermissionError("The verified refusal history changed.")
            else:
                delegation = await db.get(DelegatedSession, reviewer)
                if (reviewer_turn.status != "failed" or reviewer_turn.result_accepted is True
                        or any(i.principal_id == f"agent:{reviewer}" for i in value.implementers)
                        or delegation is None or (
                            delegation.parent_session_id, delegation.parent_turn_id, delegation.initial_turn_id,
                            delegation.actor_id, delegation.tool_call_id,
                        ) != (scope.session_id, root.id, reviewer_turn.id, actor.id, f"acceptance:{row.id}")
                        or final.receipt_references or final.review_judgments
                        or await db.scalar(select(AcceptanceRecord.id).where(
                            AcceptanceRecord.submission_id == row.id,
                            AcceptanceRecord.kind.in_(("opinion", "opinion_conflict", "review")),
                        ).limit(1))):
                    raise PermissionError("The failed reviewer has an opinion or an ambiguous outcome.")
        elif gaps and "delivery_merge_missing" in gaps:
            from .delivery_review_return import blocked_delivery_release

            await blocked_delivery_release(database, db, scope, root, actor, row, value, final, dispatch,
                                           current_effect_id, live=live)
            return
        else:
            raise PermissionError("The final decision does not permit release.")
        if await db.scalar(select(AcceptanceRecord.id).join(
            AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceRecord.submission_id,
        ).where(
            AcceptanceSubmission.session_id == scope.session_id, AcceptanceSubmission.turn_id == root.id,
            AcceptanceRecord.kind == "merge",
        ).limit(1)):
            raise PermissionError("The rejected submission has a merge receipt.")
        uncertain = select(Effect.id).where(
            Effect.session_id == scope.session_id,
            Effect.state.not_in(("confirmed", "not_dispatched")),
        )
        if current_effect_id is not None:
            uncertain = uncertain.where(Effect.id != current_effect_id)
        if await db.scalar(uncertain.limit(1)) or await db.scalar(select(Effect.id).where(
            Effect.session_id == reviewer,
            Effect.state.not_in(("confirmed", "not_dispatched")),
        ).limit(1)):
            raise PermissionError("The original turn has an unresolved action; its claim cannot be released.")

    async def _require_no_competing_work(
        self, db: Any, scope: RunScope, root: Any, current_effect_id: str | None,
    ) -> None:
        """Reject submission history, unresolved effects and competing descendants."""
        from sqlalchemy import select

        from ..acceptance_models import AcceptanceSubmission
        from ..agent_graph_models import AgentGraphInvocation
        from ..delegation_models import DelegatedSession, session_tree
        from ..models import Effect, Turn

        sessions = session_tree(scope.session_id)
        if await db.scalar(select(AcceptanceSubmission.id).where(
            AcceptanceSubmission.session_id.in_(sessions),
        ).limit(1)):
            raise PermissionError("The goal has acceptance submission history.")
        uncertain = select(Effect.id).where(
            Effect.session_id.in_(sessions), Effect.state.not_in(("confirmed", "not_dispatched")),
        )
        if current_effect_id is not None:
            uncertain = uncertain.where(Effect.id != current_effect_id)
        if (await db.scalar(uncertain.limit(1))
                or await db.scalar(select(Turn.id).where(
                    Turn.session_id.in_(sessions), Turn.id != scope.turn_id,
                    Turn.status.not_in(("completed", "failed", "stopped", "included")),
                ).limit(1))
                or await db.scalar(select(AgentGraphInvocation.id).where(
                    AgentGraphInvocation.root_turn_id == root.id,
                    AgentGraphInvocation.state.not_in(("succeeded", "failed", "cancelled")),
                ).limit(1))
                or await db.scalar(select(DelegatedSession.session_id).where(
                    DelegatedSession.parent_session_id.in_(sessions),
                    DelegatedSession.tool_call_id.like("acceptance:%"),
                ).limit(1))):
            raise PermissionError("The original goal has uncertain or competing work.")

    async def _pre_submission_blocked_claim(
        self, db: Any, scope: RunScope, root: Any, current_effect_id: str | None,
    ) -> None:
        """Verify the completed graph and absence of competing pre-submission work."""
        from ..agent_graph_contracts import AgentNode
        from ..agent_graph_models import AgentGraphAdmission, AgentGraphRun
        from ..agent_graph_result import read_result_receipt
        from ..agent_graph_service import _admitted_manifest

        database = self.connections.database
        await self._require_no_competing_work(db, scope, root, current_effect_id)
        admission = await db.get(AgentGraphAdmission, root.id)
        run = await db.get(AgentGraphRun, root.id)
        if admission is None or admission.root_turn_id != root.id or run is None or run.state != "completed":
            raise PermissionError("The original root graph is not completed.")
        definition, _ = _admitted_manifest(admission)
        receipt = await read_result_receipt(db, database, root.id)
        if receipt is not None and receipt.state != "satisfied":
            raise PermissionError("The original graph result is not satisfied.")
        terminal, _ = await database.graphs.settled_terminal_visits(db, root.id, definition)
        if len(terminal) != 1:
            raise PermissionError("The original graph has no unambiguous terminal visit.")
        node, _, output = terminal[0]
        if (not isinstance(node, AgentNode) or output.outcome != "blocked"
                or not any(tool.kind == "builtin" and tool.name == "submit_acceptance_candidate"
                           for tool in node.tools)):
            raise PermissionError("The terminal visit is not a blocked submission-capable agent.")

    async def _failed_root_claim(
        self, db: Any, scope: RunScope, root: Any, actor: Any,
        claim: Any, current_effect_id: str | None,
    ) -> None:
        """Only release a proven pre-dispatch failure or an interrupted model visit."""
        from app.capabilities import descriptor_for
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from ..agent_graph_contracts import AgentNode, DeterministicNode
        from ..agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
        from ..agent_graph_result import read_result_receipt
        from ..agent_graph_service import _admitted_manifest
        from ..connector_effects import load_evidence
        from ..delegation_models import session_tree
        from ..models import Effect

        database = self.connections.database
        if root.status != "failed" or root.result_accepted is True or root.result_fingerprint:
            raise PermissionError("The original goal is not a failed owner-authored root.")
        goal = await self._blocked_goal_binding(db, scope, root, actor)
        if goal.acceptance_summary is not None:
            raise PermissionError("The failed root has a final review decision.")
        await self._require_no_competing_work(db, scope, root, current_effect_id)
        admission = await db.get(AgentGraphAdmission, root.id)
        run = await db.get(AgentGraphRun, root.id)
        if admission is None or admission.root_turn_id != root.id or run is None or run.state != "blocked":
            raise PermissionError("The failed root graph is not blocked.")
        try:
            definition, _ = _admitted_manifest(admission)
            node = definition.node(run.node_id)
        except (PermissionError, ValueError, TypeError, StopIteration):
            raise PermissionError("The failed root graph is unavailable.") from None
        visit = await db.get(AgentGraphVisit, (root.id, run.visit))
        if (visit is None or visit.node_id != run.node_id or visit.invocation_id is not None
                or visit.output is not None or visit.output_digest is not None
                or visit.conversation_ref is not None):
            raise PermissionError("The failed root visit is not pending.")
        pending = list(await db.scalars(select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == root.id,
            AgentGraphVisit.invocation_id.is_(None),
            AgentGraphVisit.output.is_(None),
            AgentGraphVisit.output_digest.is_(None),
        )))
        if len(pending) != 1 or pending[0].ordinal != visit.ordinal:
            raise PermissionError("The failed root graph has ambiguous open visits.")
        if await read_result_receipt(db, database, root.id) is not None:
            raise PermissionError("The failed root has a graph result receipt.")
        claim_key = (claim.created_at, claim.id)
        effects = list(await db.scalars(select(Effect).where(
            Effect.session_id.in_(session_tree(scope.session_id)),
        ).order_by(Effect.created_at, Effect.id)))
        if isinstance(node, AgentNode):
            from .youtrack_claim import require_interrupted_claim

            await require_interrupted_claim(
                database, db, root, goal, actor, admission, definition, visit, claim,
                [row for row in effects if row.id != current_effect_id],
            )
            return
        refusal = {"gitlab_create_commit": "stale_before_image", REFRESH_OPERATION: "refused"}
        if not isinstance(node, DeterministicNode) or node.operation not in refusal:
            raise PermissionError("The failed root graph is not blocked at a withheld source write.")
        operation = node.operation
        after = [
            row for row in effects
            if row.id != current_effect_id and (row.created_at, row.id) > claim_key
        ]
        if len(after) != 1:
            raise PermissionError("The failed root has no sole post-claim withheld source write.")
        row = after[0]
        if (row.session_id != scope.session_id or row.turn_id != root.id
                or row.actor_id != actor.id or row.state != "not_dispatched" or not row.settled_at):
            raise PermissionError("The source write receipt is not a proven non-dispatch.")
        try:
            raw_arguments = database.security.unseal(row.arguments)
            if isinstance(raw_arguments, bytes):
                raw_arguments = raw_arguments.decode()
            if not isinstance(raw_arguments, str) or row.fingerprint != hashlib.sha256(
                f"{row.tool_name}:{raw_arguments}".encode()
            ).hexdigest():
                raise ValueError
        except (InvalidToken, ValueError, UnicodeDecodeError):
            raise PermissionError("The source write receipt identity is invalid.") from None
        try:
            evidence = load_evidence(database, row)
        except ToolFailed:
            raise PermissionError("The source write receipt is unavailable.") from None
        binding = evidence.binding
        descriptor = descriptor_for(binding.operation)
        grant = next((item for item in binding.scope.grants if item.id == binding.grant_id), None)
        if (descriptor is None or descriptor.provider != "gitlab" or descriptor.effect == "read"
                or binding.operation != operation or binding.grant_id != node.grant_id
                or binding.scope.session_id != scope.session_id
                or binding.scope.turn_id != root.id or binding.scope.actor_id != actor.id
                or binding.scope.visibility != "private"
                or binding.scope.goal_generation != goal.generation
                or binding.scope.goal_contract != database.goals.contract(goal)
                or binding.run_id != f"{root.id}:visit:{run.visit}"
                or binding.call_id != f"visit_{run.visit}"
                or binding.effect_id() != row.id
                or grant is None or grant.kind != descriptor.provider or grant.read_only
                or row.tool_name != scoped_operation_name(grant.kind, grant.id, binding.operation)
                or evidence.requester_auth_version != actor.auth_version
                or evidence.requester_role != actor.role
                or not evidence.proves_refusal(refusal[operation])):
            raise PermissionError("The source write receipt is not the proven pre-dispatch refusal.")

    async def _confirmed_tracker_issue(self, scope: RunScope, grant: Grant,
                                       args: dict[str, Any], *, action: str,
                                       current_effect_id: str | None = None, dispatch_db: Any = None) -> dict[str, Any]:
        """Bind a tracker transition to the session's confirmed provider receipt."""
        product = grant.policy.get("product") or {}
        issue_id = args.get("issue_id")
        project = args.get("project") if product.get("account_scope") == "full" else product.get("project_id")
        if not isinstance(issue_id, str) or not isinstance(project, str):
            raise PermissionError("The tracker action requires a confirmed issue binding.")
        if action == CLOSE_DUPLICATE_OPERATION:
            from .youtrack_duplicate import resolve_duplicate_target

            return await resolve_duplicate_target(
                self.connections.database, scope, grant, args, project=project,
            )
        from sqlalchemy import select

        from ..connector_effects import load_evidence
        from ..models import Effect, Session, Turn, User
        from .youtrack_claim import confirmed_claim

        decision = None
        if action == SETTLE_OPERATION:
            from .youtrack_delivery import delivery_decision

            decision = await delivery_decision(
                self.connections.database, scope, args["submission_id"],
                grant=grant, issue_id=issue_id, project=project, arguments=args,
                **({"dispatch_db": dispatch_db} if dispatch_db is not None else {}),
            )
            same_turn = getattr(decision, "direct_goal", False) is True
            if (decision.issue_id != issue_id
                    or (decision.claim_turn_id == decision.root_turn_id) != same_turn):
                raise PermissionError("The issue is not pinned to this delivery.")
        turn_id = decision.claim_turn_id if decision else scope.turn_id
        require_claim = action in {STOP_OPERATION, SETTLE_OPERATION}
        operation = CLAIM_OPERATION if require_claim else "youtrack_issue_find_or_create"
        full_name = scoped_operation_name(grant.kind, grant.id, operation)
        receipts = select(Effect).where(
            Effect.session_id == scope.session_id,
            Effect.actor_id == scope.actor_id,
            Effect.tool_name == full_name,
            Effect.state == "confirmed",
        )
        recovery_actor = None
        async with (nullcontext(dispatch_db) if dispatch_db is not None else self.connections.database.sessions()) as db:
            if action == STOP_OPERATION:
                if dispatch_db is not None:
                    await db.get(User, scope.actor_id, with_for_update={"read": True})
                    await db.get(Session, scope.session_id, with_for_update=True)
                # Never search backwards for a matching issue behind a newer claim.
                rows = (await db.scalars(receipts.order_by(Effect.settled_at.desc().nulls_first()).limit(2))).all()
                if not rows or not rows[0].settled_at or (
                    len(rows) == 2 and rows[0].settled_at == rows[1].settled_at
                ):
                    raise PermissionError("The session has no unambiguous latest claim.")
                rows = rows[:1]
                turn_id = rows[0].turn_id
                from .delivery_review_return import (
                    HANDOFF_RELEASE_PREFIX,
                    RELEASE_PREFIX,
                    require_handoff_release,
                    require_release_pin,
                )

                current = await db.get(Turn, scope.turn_id)
                automated = current is not None and current.request_key.startswith((RELEASE_PREFIX, HANDOFF_RELEASE_PREFIX))
                if current is not None and automated:
                    guard = (require_handoff_release if current.request_key.startswith(HANDOFF_RELEASE_PREFIX)
                             else require_release_pin)
                    await guard(
                        self.connections.database, db, current, rows[0], grant, issue_id, project, current_effect_id,
                    )
                if turn_id != scope.turn_id:
                    from cryptography.fernet import InvalidToken

                    prior = await db.get(Turn, turn_id)
                    session = await db.get(Session, scope.session_id)
                    recovery_actor = await db.get(User, scope.actor_id)
                    if (prior is None or prior.status not in {"failed", "stopped", "completed"} or prior.parent_turn is not None
                            or prior.actor_id != scope.actor_id or prior.session_id != scope.session_id
                            or session is None or session.owner_id != scope.actor_id
                            or session.visibility != "private" or scope.visibility != "private"
                            or session.active_turn != scope.turn_id or session.deleted or session.archived
                            or recovery_actor is None or not recovery_actor.enabled):
                        raise PermissionError("Only the original private-session owner can stop this turn's claim.")
                    if await db.scalar(select(Effect.id).where(
                        Effect.session_id == scope.session_id, Effect.turn_id == turn_id,
                        Effect.state.not_in(("confirmed", "not_dispatched")),
                    ).limit(1)):
                        raise PermissionError("The original turn has an unresolved action; its claim cannot be released.")
                    if prior.status == "completed" and not automated:
                        try:
                            await self._blocked_root_claim(
                                db, scope, prior, recovery_actor, current_effect_id, live=dispatch_db is None,
                            )
                        except PermissionError:
                            raise
                        except (ValueError, TypeError, OSError, KeyError, InvalidToken, ToolFailed) as error:
                            raise PermissionError("The blocked goal evidence is unavailable.") from error
                    elif prior.status == "failed":
                        try:
                            await self._failed_root_claim(
                                db, scope, prior, recovery_actor, rows[0], current_effect_id,
                            )
                        except PermissionError:
                            raise
                        except (ValueError, TypeError, OSError, KeyError, InvalidToken, ToolFailed) as error:
                            raise PermissionError("The failed goal evidence is unavailable.") from error
            else:
                rows = (await db.scalars(receipts.where(Effect.turn_id == turn_id).limit(50))).all()
        if decision and len(rows) != 1:
            raise PermissionError("The delivery requires one unambiguous original claim.")
        for row in rows:
            try:
                evidence = load_evidence(self.connections.database, row)
            except ToolFailed:
                continue
            if (evidence.binding.grant_id != grant.id
                    or evidence.binding.operation != operation
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.turn_id != turn_id):
                continue
            value = (evidence.host_result or {}).get("value")
            if require_claim:
                if recovery_actor is not None and (
                    evidence.requester_auth_version != recovery_actor.auth_version
                    or evidence.requester_role != recovery_actor.role
                    or evidence.binding.scope.visibility != "private" or evidence.binding.effect_id() != row.id
                ):
                    continue
                if recovery_actor is None and value is None:
                    continue
                value = confirmed_claim(evidence, grant, issue_id, project)
                if value is None or (decision and decision.claim_comment_id != value["comment_id"]):
                    continue
                return {**value, "decision": decision} if decision else value
            if not isinstance(value, dict) or value.get("issue_id") != issue_id:
                continue
            if (value.get("project") or {}).get("id") != project:
                continue
            return value
        raise PermissionError("This target is not the issue confirmed by this run and grant.")

    async def recover_host_result(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any], *,
                                  host_invocation: HostInvocation) -> Any:
        """Return only an already-confirmed host receipt; never dispatch or reserve."""
        try:
            full_name, args = self._host_request(scope, grant, name, arguments, host_invocation)
        except (TypeError, ValueError, KeyError):
            raise ToolFailed("The connector request is invalid.") from None
        if name not in OPERATIONS:
            raise ToolFailed("This operation has no recoverable connector receipt.")
        binding = ConnectorBinding(scope=scope, operation=name, grant_id=grant.id, run_id=host_invocation.run_id,
                                   call_id=host_invocation.call_id, input_id=host_invocation.input_id)
        identity = binding.effect_id()
        async def authorize() -> None:
            await self._authorize(scope, grant, name, args, host_invocation.input_id, host_invocation, effect,
                                  claim=False)

        effect = ConnectorEffect(self.connections.database, identity, binding, full_name, arguments, authorize)
        confirmed_issue = await self._authorize(
            scope, grant, name, args, host_invocation.input_id, host_invocation, effect, claim=False,
        )
        state, evidence = await effect.retained_state()
        if name == STOP_OPERATION and state in {"pending", "failed"} and confirmed_issue is not None:
            from .youtrack_claim import recover_stop_operation

            credentials = await self.connections.credentials_for_grant(
                grant, authorize=authorize, write=True,
            )
            try:
                result = await recover_stop_operation(effect, confirmed_issue, credentials, grant=grant)
            except ConnectorError as error:
                raise ToolFailed(str(error)) from None
            await self._check_reserved_output(scope, host_invocation, result)
            return await self._retain_confirmed_result(
                scope, host_invocation, effect, result, credentials,
            )
        if (state != "confirmed"
                or not any(item.outcome == "confirmed" for item in evidence.observations)):
            raise ToolFailed(CONFIRMED_RESULT_UNAVAILABLE)
        host_result = evidence.host_result
        if host_result is not None:
            if set(host_result) != {"value"}:
                raise ToolFailed(CONFIRMED_RESULT_UNAVAILABLE)
            try:
                encoded = json.dumps(host_result["value"], ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()
                if len(encoded) > 256 * 1024:
                    raise ValueError("Result exceeds the retention limit.")
            except (TypeError, ValueError, OverflowError):
                raise ToolFailed(
                    CONFIRMED_RESULT_UNAVAILABLE,
                ) from None
            return host_result["value"]
        recovered = None
        if name == CLAIM_OPERATION and confirmed_issue is not None:
            from .youtrack_claim import confirmed_claim

            recovered = confirmed_claim(evidence, grant, args["issue_id"], confirmed_issue["project"]["id"])
        elif name == STOP_OPERATION and confirmed_issue is not None:
            from .youtrack_claim import confirmed_stop

            try:
                from importlib import import_module

                work = import_module("agent_workspace.youtrack.work")
            except ImportError:
                work = None
            if work is not None:
                recovered = confirmed_stop(
                    evidence, grant, confirmed_issue, issue=args["issue_id"],
                    key=confirmed_issue["id_readable"], project=confirmed_issue["project"]["id"],
                    session=scope.session_id, host=effect.database.settings.installation_id,
                    arguments=effect.arguments, work=work,
                )
        elif name == "youtrack_issue_comment":
            recovered = recover_comment_result(evidence, args, confirmed_issue)
        if recovered is None:
            raise ToolFailed(CONFIRMED_RESULT_UNAVAILABLE)
        await self._check_reserved_output(scope, host_invocation, recovered)
        credentials = await self.connections.credentials_for_grant(
            grant, authorize=authorize, write=True,
        )
        return await self._retain_confirmed_result(
            scope, host_invocation, effect, recovered, credentials,
        )

    async def _retain_confirmed_result(self, scope: RunScope, host_invocation: HostInvocation | None,
                                       effect: ConnectorEffect, result: Any, credentials: dict[str, Any],
                                       ctx: RunContext[RunScope] | None = None) -> Any:
        """One redaction and JSON projection for every retained host result."""
        from ..presentation import redact
        from ..settings import gateway_secret_values
        from ..source_captures import credential_secrets

        result = redact(result, [*gateway_secret_values(self.connections.database.settings),
                                 *credential_secrets(credentials)])
        await self._check_reserved_output(scope, host_invocation, result, ctx)
        try:
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            if len(encoded) > 256 * 1024:
                raise ValueError("Result exceeds the retention limit.")
            result = json.loads(encoded)
        except (TypeError, ValueError, OverflowError):
            raise ToolFailed("The confirmed connector result cannot be retained and will not be repeated.") from None
        await effect.retain_host_result(result)
        return result
