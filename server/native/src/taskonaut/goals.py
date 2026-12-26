"""Goal controls and idempotent continuation through ordinary native turns.

Every writer fences the requester, then the session. The dispatcher reads only
settled native results and admits the next turn in that same transaction.
"""

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from app.connector_outcomes import GoalEffect
from app.mcp_tools import MCP_NAMES
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import GraphReference, LaunchParameters, ReviewedTarget
from .contracts import PREPARED_TURN, Grant, NewMessage, RunScope
from .delegation_models import DelegatedSession
from .goal_contracts import (
    GOAL_CONTROL_TOOLS,
    INFRASTRUCTURE_WRITE_ALLOWANCES,
    MAX_GOAL_OBJECTIVE_CHARS,
    WORKSPACE_TOOL_EFFECTS,
    EngineeringGoalTerms,
    GoalContractSnapshot,
    connector_goal_effect,
)
from .goal_models import Goal, GoalReceipt, GoalTurn
from .integrations.targets import connector_claim_target, gitlab_project_id
from .model_catalog import ModelSelection
from .models import STOPPABLE_TURN_STATES, Effect, Message, MessageSource, Session, Turn, TurnImage, User, now
from .swarm_models import SwarmMember

logger = logging.getLogger(__name__)


class _GoalAuthorizationRace(Exception):
    """A fresh goal's first admission raced a writer; retry in a new transaction."""

    def __init__(self, error: Exception):
        super().__init__(str(error))
        self.error = error


if TYPE_CHECKING:
    from .database import Database
    from .review_repair_contracts import ReviewRepairContract

BUSY = (*STOPPABLE_TURN_STATES, "saving")
HELP = "Use /goal <objective>, /goal edit <objective>, /goal pause, /goal resume, or /goal clear."
COMMAND = re.compile(r"^/goal(?:\s|$)")


@dataclass(frozen=True)
class GoalToolAdmission:
    """The contract target and the durable claim target one call would touch."""

    target: str
    effect: GoalEffect
    # GitLab writes claim their branches or merge requests while the contract
    # still grants the selected account. ``None`` means the contract target is
    # already the claim target.
    claim_target: str | None = None


def is_goal_command(prompt: str) -> bool:
    return not prompt.startswith(("    ", "\t")) and bool(COMMAND.match(prompt.lstrip()))


def parse_command(prompt: str) -> tuple[str, str, int | None]:
    value = prompt.strip()[5:].strip()
    if not value:
        return "view", "", None
    if value in {"pause", "resume", "clear"}:
        return value, "", None
    action = "edit" if re.match(r"edit(?:\s|$)", value) else "set"
    if action == "edit":
        value = value[4:].strip()
    budget = None
    if value.startswith("--budget"):
        match = re.match(r"--budget\s+([1-9]\d{0,8}|none)\s+(.+)", value, re.DOTALL)
        if not match:
            raise HTTPException(422, "Use /goal --budget <positive token count> <objective>.")
        budget, value = int(match[1]) if match[1] != "none" else None, match[2].strip()
    if not value or len(value) > MAX_GOAL_OBJECTIVE_CHARS:
        raise HTTPException(
            422,
            f"A goal objective must contain 1–{MAX_GOAL_OBJECTIVE_CHARS:,} characters. " + HELP,
        )
    return action, value, budget


def continuation_parameters(
    parameters: LaunchParameters, continuation: ReviewRepairContract, *, stopped: bool,
) -> LaunchParameters:
    """Build explicit continuation parameters from a retained repair contract."""
    subject = continuation.subject.model_dump(mode="json")
    finding = continuation.finding
    related = finding.get("related_files")
    related_files = "\n".join(item for item in related if isinstance(item, str)) if isinstance(related, list) else ""
    line = finding.get("line")
    values: dict[str, Any] = {
        "issue_key": continuation.issue_key,
        "repo_id": int(subject["project_id"]),
        "target_ref": subject["target_branch"],
        "repair_continuation": True,
        "review_finding_file": finding.get("file") if isinstance(finding.get("file"), str) else "",
        "review_finding_line": line if type(line) is int else 0,
        "review_finding_defect": finding.get("defect") if isinstance(finding.get("defect"), str) else "",
        "review_finding_fix": finding.get("fix") if isinstance(finding.get("fix"), str) else "",
        "review_related_files": related_files,
    }
    if stopped:
        values.update(mr_iid=subject["iid"], repair_head_sha=subject["sha"])
    cleared = {key: value for key, value in parameters.items()
               if key not in {"existing_only", "mr_iid", "repair_head_sha", "review_context"}}
    return cast(LaunchParameters, {**cleared, **values})


class Goals:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def turn_tokens(turn: Turn) -> int:
        usage = json.loads(turn.usage)
        return max(0, int(usage.get("input_tokens", 0))) + max(0, int(usage.get("output_tokens", 0)))

    def contract(self, goal: Goal) -> GoalContractSnapshot | None:
        if goal.contract_terms is None:
            return None
        return GoalContractSnapshot(
            generation=goal.generation, session_id=goal.session_id,
            objective=self.database.security.unseal(goal.objective).decode(),
            terms=EngineeringGoalTerms.model_validate_json(self.database.security.unseal(goal.contract_terms)),
        )

    def check_deadline(self, goal: Goal) -> None:
        contract = self.contract(goal)
        if contract is not None and contract.terms.expired(datetime.now(UTC)):
            raise PermissionError("The engineering goal deadline expired. The owner must reauthorize its terms.")

    @staticmethod
    def bind_targets(terms: EngineeringGoalTerms, session_id: str, grants: list[Grant]) -> None:
        known = {f"workspace:{session_id}", *(f"grant:{grant.id}" for grant in grants)}
        if not set(terms.allowed_targets) <= known:
            raise HTTPException(422, "Engineering targets must reference selected grant IDs or this session workspace.")
        from .acceptance_contracts import (
            BrowserAcceptancePolicy,
            DeliveryAcceptancePolicy,
            GitAcceptancePolicy,
            ResearchAcceptancePolicy,
        )

        policy = terms.acceptance_policy
        if terms.acceptance_phase == "operation":
            if policy is not None or terms.runtime_requirement is not None or terms.deployment is not None:
                raise HTTPException(422, "Operation acceptance has no Git policy; it requires authenticated resource terms.")
            return
        if policy is None:
            return  # Historical/absent policy remains blocked, never inferred.
        if isinstance(policy, DeliveryAcceptancePolicy):
            if terms.acceptance_phase != "source":
                raise HTTPException(422, "Reviewed delivery is the source phase of one merge request.")
            selected = [grant for grant in grants if grant.id == policy.grant_id and grant.kind == "gitlab"]
            if (len(selected) != 1 or selected[0].policy.get("product", {}).get("account_scope") != "full"
                    or not re.fullmatch(r"[1-9][0-9]*", policy.project_id)):
                raise HTTPException(422, "Select an admitted GitLab account and an explicit numeric delivery project ID.")
            if (f"grant:{policy.grant_id}" not in terms.allowed_targets
                    or "read" not in terms.allowed_effects):
                raise HTTPException(422, "Reviewed delivery requires read authority over the selected GitLab grant.")
            if terms.plays_push_checks:
                from app.integrations.gitlab import PUSH_JOB_OPERATION

                from .connection_policy import ConnectionPolicy

                if (selected[0].read_only or "publish" not in terms.allowed_effects
                        or not ConnectionPolicy.model_validate(selected[0].policy).allows(PUSH_JOB_OPERATION)):
                    raise HTTPException(422, "The selected GitLab grant must permit reviewed delivery and push checks.")
            if policy.stand is not None:
                from .delivery_stand import selected

                try:
                    selected(terms, grants)
                except PermissionError as error:
                    raise HTTPException(422, str(error)) from None
            return
        if isinstance(policy, BrowserAcceptancePolicy):
            if terms.acceptance_phase != "research":
                raise HTTPException(422, "Browser acceptance is a research-phase verification.")
            required = {"read", "write"} if policy.allow_mutations else {"read"}
            if (f"workspace:{session_id}" not in terms.allowed_targets
                    or not required <= set(terms.allowed_effects)):
                raise HTTPException(
                    422, "Browser acceptance requires the session workspace target and its read/write allowance.",
                )
            return
        if terms.acceptance_phase == "research":
            if not isinstance(policy, ResearchAcceptancePolicy) or terms.runtime_requirement is not None:
                raise HTTPException(422, "Research requires owner-authored coverage and no runtime/Git identity.")
        else:
            if not isinstance(policy, GitAcceptancePolicy):
                raise HTTPException(422, "Source/runtime acceptance requires an explicit GitLab policy.")
            selected = [grant for grant in grants if grant.id == policy.grant_id and grant.kind == "gitlab"]
            if (len(selected) != 1 or selected[0].policy.get("product", {}).get("account_scope") != "full"
                    or not re.fullmatch(r"[1-9][0-9]*", policy.project_id)):
                raise HTTPException(422, "Select an admitted GitLab account and an explicit numeric acceptance project ID.")
            if f"grant:{policy.grant_id}" not in terms.allowed_targets or "read" not in terms.allowed_effects:
                raise HTTPException(422, "Acceptance requires read authority over the selected GitLab grant.")
            if terms.acceptance_phase in {"runtime", "runnable"} and (
                terms.runtime_requirement is None and terms.deployment is None
            ):
                raise HTTPException(422, "A target phase requires an explicit runtime or deployment requirement.")

    @staticmethod
    def authorize_tool(
        scope: RunScope, name: str, args: dict[str, Any], grants: list[Grant], *, grant_id: str | None = None,
        continuation: bool = False,
    ) -> GoalToolAdmission | None:
        contract = scope.goal_contract
        if contract is None:
            return None
        terms = contract.terms
        if name == "gitlab_play_push_job" and (not continuation or not terms.plays_push_checks):
            raise PermissionError("Post-merge checks require an authorized host continuation.")
        if name == "gitlab_merge_merge_request":
            from .acceptance_contracts import DeliveryAcceptancePolicy

            # A reviewed delivery is merged by the host continuation after the
            # assigned review. It is never a model-chosen operation. Other
            # engineering and explicit non-engineering paths are unchanged.
            if isinstance(terms.acceptance_policy, DeliveryAcceptancePolicy) and not continuation:
                raise PermissionError(
                    "A reviewed delivery merge requires the verified host continuation, not a generic host write.",
                )
        if name in GOAL_CONTROL_TOOLS and grant_id is None:
            return
        effect: GoalEffect | None
        claim_target: str | None = None
        if name in WORKSPACE_TOOL_EFFECTS and grant_id is None:
            target = f"workspace:{scope.session_id}"
            effect = WORKSPACE_TOOL_EFFECTS[name]
            if name == "browser_action":
                from .browser_policy import PERMITTED_ACTIONS, STATEFUL_ACTIONS

                command = args.get("command")
                action = command.get("action") if isinstance(command, dict) else getattr(command, "action", None)
                effect = "write" if action in STATEFUL_ACTIONS or action not in PERMITTED_ACTIONS else "read"
            Goals.workspace_path(args)
            if name == "workspace_command" and not {
                "read", "write", "publish", "deploy", "delete",
            } <= set(terms.allowed_effects):
                # Pinned argv is reproducible, not proof of a read-only or
                # narrower business effect. Keep opaque commands conservative.
                raise PermissionError("Workspace commands require all engineering effect allowances.")
        else:
            # The canonical capability catalog supplies the host-authored descriptors;
            # no name/prefix heuristic or provider readOnlyHint grants authority.
            from app.capabilities import descriptor_for

            desc = descriptor_for(name)
            if desc is None:
                raise PermissionError("This opaque or unsupported operation has no engineering authorization.")
            candidates = [grant for grant in grants if grant.kind == desc.provider and (grant_id is None or grant.id == grant_id)]
            if len(candidates) != 1:
                raise PermissionError("Resolve exactly one admitted grant before engineering connector dispatch.")
            grant = candidates[0]
            effect = connector_goal_effect(name, args, desc.effect)
            if effect != "read" and grant.read_only:
                raise PermissionError("The admitted grant is read-only.")
            from app.integrations.remediation import COMMIT_OPERATION

            if (name in {"gitlab_create_commit", COMMIT_OPERATION} and "delete" not in terms.allowed_effects
                    and any(action.get("action") == "delete" for action in args.get("actions", []))):
                raise PermissionError("Deleting repository files also requires the engineering delete allowance.")
            if name == "gitlab_api_write" and not {"write", "publish", "deploy", "delete"} <= set(terms.allowed_effects):
                raise PermissionError("General GitLab API mutations require all engineering mutation allowances.")
            from .acceptance_contracts import DeliveryAcceptancePolicy

            if (isinstance(terms.acceptance_policy, DeliveryAcceptancePolicy)
                    and desc.provider == "gitlab" and effect != "read"):
                if name == "gitlab_api_write":
                    raise PermissionError(
                        "Reviewed delivery does not allow the opaque gitlab_api_write operation; "
                        "use the typed GitLab operation for the sealed project.",
                    )
                policy = terms.acceptance_policy
                expected = gitlab_project_id(policy.project_id)
                actual = gitlab_project_id(args.get("project_id"))
                if expected is None or grant.id != policy.grant_id or actual != expected:
                    raise PermissionError(
                        "Reviewed delivery GitLab mutations must use the selected grant and exact numeric project.",
                    )
            if name in MCP_NAMES and effect != "read" and not {
                "read", "write", "publish", "deploy", "delete",
            } <= set(terms.allowed_effects):
                raise PermissionError("An opaque MCP call requires all engineering effect allowances.")
            required = INFRASTRUCTURE_WRITE_ALLOWANCES.get(name)
            if required is not None and not required <= set(terms.allowed_effects):
                raise PermissionError("Infrastructure mutations require the engineering allowances they can produce.")
            target = f"grant:{grant.id}"
            claim_target = connector_claim_target(name, args, grant_id=grant.id, provider=desc.provider)
        if terms.review_completion is not None and effect != "read":
            raise PermissionError("Only the host can complete a tracker review after runtime acceptance.")
        if target not in terms.allowed_targets or effect not in terms.allowed_effects:
            raise PermissionError("The admitted engineering contract does not allow this target/effect.")
        return GoalToolAdmission(
            target=target, effect=effect,
            claim_target=claim_target if claim_target != target else None,
        )

    @staticmethod
    def uncontracted_admission(
        scope: RunScope, name: str, args: dict[str, Any], *, grant_id: str | None = None,
    ) -> GoalToolAdmission | None:
        """Resolve the canonical target/effect when no engineering contract exists.

        A durable target claim still fences routine reversible writes. An
        engineering contract, when present, remains the additional admission for
        high-risk effects and prohibited operations. Opaque or unknown builtin
        operations keep their pre-existing path and take no claim.
        """
        if name in GOAL_CONTROL_TOOLS and grant_id is None:
            return None
        if name in WORKSPACE_TOOL_EFFECTS and grant_id is None:
            Goals.workspace_path(args)
            return GoalToolAdmission(f"workspace:{scope.session_id}", WORKSPACE_TOOL_EFFECTS[name])
        if grant_id is None:
            return None
        from app.capabilities import descriptor_for

        desc = descriptor_for(name)
        if desc is None:
            return None
        target = f"grant:{grant_id}"
        claim_target = connector_claim_target(name, args, grant_id=grant_id, provider=desc.provider)
        return GoalToolAdmission(
            target, connector_goal_effect(name, args, desc.effect),
            claim_target=claim_target if claim_target != target else None,
        )

    @staticmethod
    def workspace_path(args: dict[str, Any]) -> None:
        path = args.get("path", ".")
        if not isinstance(path, str) or "\x00" in path or "\\" in path:
            raise PermissionError("Engineering file operations require a workspace path.")
        parsed = PurePosixPath(path)
        if ".." in parsed.parts or (parsed.is_absolute() and not parsed.is_relative_to("/workspace")):
            raise PermissionError("Engineering file operations cannot escape the session workspace.")

    def view(self, goal: Goal | None) -> dict[str, Any] | None:
        if goal is None or goal.status == "cleared":
            return None

        def unseal(value: str | None) -> bytes | None:
            if not value:
                return None
            try:
                return self.database.security.unseal(value)
            except InvalidToken:
                return None

        objective = unseal(goal.objective)
        reason = unseal(goal.reason)
        result = {
            "objective": objective.decode() if objective is not None else "", "elapsed_seconds": 0,
            "status": goal.status, "generation": goal.generation, "owner_id": goal.owner_id,
            "token_budget": goal.token_budget, "tokens_used": goal.tokens_used,
            "turns": goal.turns, "blocked_count": goal.blocked_count, "created_at": goal.created_at,
            "reason": reason.decode() if reason is not None else "",
        }
        contract = self.contract(goal) if objective is not None else None
        if contract is not None:
            result["contract"] = contract.model_dump(mode="json")
        sealed_summary = unseal(goal.acceptance_summary)
        if sealed_summary is not None:
            summary = json.loads(sealed_summary)
            if summary["candidate"]["generation"] == goal.generation:
                result["acceptance"] = summary
        return result

    async def block_acceptance(self, submission_id: str, reason: str) -> None:
        from .acceptance import Candidate
        from .acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
        from .acceptance_service import (
            pending_decision,
            retained_checks,
            retained_judgments,
            retained_report,
            settlement_summary,
        )

        async with self.database.sessions.begin() as db:
            row = await db.get(AcceptanceSubmission, submission_id)
            if row is None:
                return
            if await db.get(AcceptanceRecord, self.database.acceptance.decision_id(submission_id)) is not None:
                return  # One immutable settlement per submission; never replace it.
            goal = await self.database.acceptance._goal(db, row.session_id)
            await db.execute(update(Session).where(Session.id == row.session_id).values(revision=Session.revision + 1))
            await db.refresh(goal)
            dispatch = await db.get(AcceptanceDispatch, submission_id, populate_existing=True)
            if dispatch is None or dispatch.state in {"accepted", "blocked", "obsolete"}:
                return
            origin = await db.get(Turn, row.turn_id)
            newer = await db.scalar(select(Turn.id).where(
                Turn.session_id == row.session_id, Turn.created_at > origin.created_at,
                Turn.status != "stopped",
                or_(Turn.status != "included", Turn.parent_turn.is_distinct_from(origin.id)),
            ).limit(1)) if origin is not None else None
            retained = json.loads(self.database.security.unseal(goal.acceptance_summary)) if goal.acceptance_summary else {}
            superseded = newer is not None or retained.get("submission_id") != row.id or (
                row.input_id != await self.acceptance_input_frontier(db, row.turn_id)
            )
            dispatch.state = "blocked" if (
                goal.generation == row.generation and goal.status == "active" and not superseded
            ) else "obsolete"
            reviewer = await db.get(Turn, dispatch.reviewer_turn_id) if dispatch.reviewer_turn_id else None
            if goal.generation == row.generation and reviewer is not None and reviewer.status in {"completed", "failed", "stopped"}:
                goal.tokens_used += self.turn_tokens(reviewer)
            if retained.get("submission_id") != row.id or goal.generation != row.generation:
                return
            summary = settlement_summary(
                submission_id=row.id, candidate=Candidate.model_validate(retained["candidate"]),
                decision=pending_decision("acceptance_infrastructure_failed"), pending=False, recorded=True,
                research_report=retained_report(retained), report_artifact_id=retained.get("report_artifact_id"),
                report_download_url=retained.get("report_download_url"),
                review_judgments=retained_judgments(retained),
                required_checks=retained_checks(retained),
            )
            dispatch.summary = summary.model_dump_json()
            goal.acceptance_summary = self.database.security.seal(summary.model_dump_json())
            await self.database.acceptance.record(db, row.id, "decision", "final", summary.model_dump(mode="json"))
            if dispatch.state == "blocked":
                self.change(goal, "blocked", f"{summary.gaps[0].code}: {reason}")
                goal.blocked_count += 1

    async def settle_acceptance(self, submission_id, review, review_fingerprint, opinion, observation, *,
                                external_receipt=None, external_status=None) -> bool:
        from .acceptance_models import AcceptanceDispatch
        from .acceptance_service import retained_report, settlement_summary

        if await self.database.acceptance.replay(submission_id):
            return True  # The recorded settlement is authoritative; never re-decide it.
        async with self.database.sessions.begin() as db:
            row, value = await self.database.acceptance.load(db, submission_id)
            goal = await self.database.acceptance._goal(db, row.session_id)
            dispatch = await db.get(AcceptanceDispatch, submission_id, populate_existing=True)
            if dispatch is None or dispatch.state in {"accepted", "blocked", "obsolete"}:
                return True
            await self.database.acceptance.check(db, row, value)
            reviewer = await db.get(Turn, dispatch.reviewer_turn_id, populate_existing=True)
            if (reviewer is None or reviewer.status != "completed" or not reviewer.result_accepted
                or reviewer.result_fingerprint != review_fingerprint or reviewer.session_id != review.reviewer.session_id):
                raise PermissionError("The assigned review answer changed before final settlement.")
            decision, pending = await self.database.acceptance.decision(
                db, row, value, review, review_fingerprint, opinion, observation,
                external_receipt=external_receipt, external_status=external_status,
            )
            review_tokens = self.turn_tokens(reviewer)
            previous_tokens = goal.tokens_used
            if goal.token_budget is not None and goal.tokens_used + review_tokens >= goal.token_budget:
                decision = decision.with_gap("goal_budget")
                pending = False
            retained = json.loads(self.database.security.unseal(goal.acceptance_summary)) if goal.acceptance_summary else {}
            summary = settlement_summary(
                submission_id=row.id, candidate=value.candidate, decision=decision, pending=pending,
                recorded=not pending,
                research_report=retained_report(retained),
                report_artifact_id=retained.get("report_artifact_id"),
                report_download_url=retained.get("report_download_url"),
                review_judgments=opinion.judgments,
                required_checks=decision.required_checks,
            )
            if not pending:
                await self.database.acceptance.record(db, row.id, "decision", "final", summary.model_dump(mode="json"))
            # All remote object reads/writes and provider/model work finished
            # before the authority fences. Only SQL/local integrity checks remain.
            actor = await self.saved_actor(db, goal)
            await self.lock(db, actor, row.session_id)
            await db.refresh(goal)
            await db.refresh(dispatch)
            if dispatch.state in {"accepted", "blocked", "obsolete"}:
                return True
            await self.database.acceptance.check(db, row, value)
            await db.execute(update(Session).where(Session.id == reviewer.session_id).values(revision=Session.revision + 1))
            await db.refresh(reviewer)
            await self.database.acceptance.check_review_consistency(db, row.id, reviewer.id)
            if (reviewer.status != "completed" or not reviewer.result_accepted
                or reviewer.result_fingerprint != review_fingerprint or goal.tokens_used != previous_tokens):
                raise PermissionError("Acceptance answer or accounting changed before final settlement.")
            await self.database.acceptance.runtime_fence(db, row, value, settlement=summary)
            dispatch.summary = summary.model_dump_json()
            goal.acceptance_summary = self.database.security.seal(summary.model_dump_json())
            if pending:
                dispatch.state = (
                    "waiting_target" if any(gap.code == "delivery_stand_pending" for gap in decision.gaps)
                    else "waiting_ci"
                )
                return False
            goal.tokens_used += review_tokens
            await self.database.acceptance.project_final(db, goal, dispatch, summary, actor=actor)
            return True

    async def mark_source(self, db: AsyncSession, turn_id: str) -> None:
        source = await db.get(MessageSource, f"user:{turn_id}")
        if source is not None:
            provenance = json.loads(self.database.security.unseal(source.data))
            source.data = self.database.security.seal({**provenance, "sent_as_goal": True})

    async def elapsed_seconds(self, db: AsyncSession, goal: Goal) -> float:
        rows = (await db.execute(select(Turn.accepted_at, Turn.finished_at).join(
            GoalTurn, GoalTurn.turn_id == Turn.id,
        ).where(
            GoalTurn.session_id == goal.session_id, Turn.created_at >= goal.created_at,
            Turn.accepted_at.is_not(None), Turn.preparation.is_not(None), Turn.status != "included",
        ))).all()
        end = datetime.now(UTC) if goal.status == "active" else datetime.fromisoformat(goal.checked_at)
        return sum(max(0.0, ((datetime.fromisoformat(finished) if finished else end)
                            - datetime.fromisoformat(started)).total_seconds())
                   for started, finished in rows if started is not None)

    async def lock(self, db: AsyncSession, actor: User, session_id: str) -> Session:
        await self.database._actor_product_grant(db, actor)
        authorized = await db.scalar(update(User).where(
            User.id == actor.id, User.enabled.is_(True), User.auth_version == actor.auth_version,
        ).values(auth_version=User.auth_version).returning(User.id))
        if authorized is None:
            raise HTTPException(401, "Your access changed. Sign in again.")
        await self.database.allowed_session(db, session_id, actor)
        await db.execute(update(Session).where(
            Session.id == session_id,
        ).values(revision=Session.revision + 1))
        session = await db.get(Session, session_id, populate_existing=True)
        assert session is not None
        return session

    def change(self, goal: Goal, status: str, reason: str = "") -> None:
        goal.status = status
        goal.reason = self.database.security.seal(reason) if reason else ""
        goal.checked_at = now()

    async def halt(self, db: AsyncSession, session: Session, goal: Goal, *, keep_queued: bool = False) -> None:
        # Reuse native Stop's authority fence and cancellation reconciliation.
        # A saving answer keeps its settlement; it cannot schedule more work.
        bound = select(GoalTurn.turn_id).where(
            GoalTurn.session_id == session.id, GoalTurn.generation == goal.generation,
        )
        active_binding = await db.get(GoalTurn, session.active_turn) if session.active_turn else None
        if (
            active_binding is not None and active_binding.generation == goal.generation
            and session.status != "saving" and (not keep_queued or session.status != "waiting")
        ):
            session.status = "stopped"
        scope = [Turn.id.in_(bound)]
        if keep_queued:
            scope.append(Turn.status.not_in(("queued", "waiting")))
        stopped = await self.database.stop_turns(db, *scope)
        if keep_queued and stopped:
            # An intentional pause is not an execution failure on Resume when
            # retained user input requires keeping the current generation.
            await db.execute(update(GoalTurn).where(
                GoalTurn.turn_id.in_(stopped),
            ).values(decision="paused"))

    async def pause_continuation(self, db: AsyncSession, goal: Goal, reason: str) -> None:
        """Hold future automatic work without revoking an already admitted turn."""
        self.change(goal, "paused", reason)
        cancelled = await self.database.stop_turns(
            db,
            Turn.id.in_(select(GoalTurn.turn_id).where(
                GoalTurn.session_id == goal.session_id, GoalTurn.generation == goal.generation,
                GoalTurn.generated.is_(True),
            )),
            Turn.status == "queued",
        )
        if cancelled:
            await db.execute(update(GoalTurn).where(
                GoalTurn.turn_id.in_(cancelled),
            ).values(settled=True))

    async def folder_delivery(
        self, db: AsyncSession, session: Session, graph: GraphReference,
    ) -> tuple[EngineeringGoalTerms, ReviewedTarget] | None:
        from .acceptance_contracts import DeliveryAcceptancePolicy
        from .general_preferences import GeneralPreferences, general_preferences
        from .models import SessionFolder, SessionPreference

        if session.visibility != "private":
            return None
        folder_id = await db.scalar(
            select(SessionFolder.id).join(SessionPreference, (
                (SessionFolder.user_id == SessionPreference.user_id)
                & (SessionFolder.name == SessionPreference.folder)
            )).where(
                SessionPreference.user_id == session.owner_id,
                SessionPreference.session_id == session.id,
            ).with_for_update()
        )
        owner_preferences = await db.scalar(select(User.preferences).where(User.id == session.owner_id))
        if owner_preferences is None:
            return None
        profile = GeneralPreferences.model_validate(general_preferences(owner_preferences))
        matches = [
            item.terms for item in profile.folder_deliveries
            if (item.folder_id, item.graph_id, item.revision) == (folder_id, graph.id, graph.revision)
        ]
        if len(matches) != 1 or matches[0].expired(datetime.now(UTC)):
            return None
        terms = matches[0]
        policy = terms.acceptance_policy
        if not isinstance(policy, DeliveryAcceptancePolicy):
            return None
        digest = hashlib.sha256(f"{folder_id}:{terms.model_dump_json()}".encode()).hexdigest()
        return terms, ReviewedTarget(
            project_id=policy.project_id, target_branch=policy.target_branch, terms_digest=digest,
        )

    @staticmethod
    def command_identity(session_id: str, actor_id: str, request_key: str) -> str:
        return hashlib.sha256(f"goal:{session_id}:{actor_id}:{request_key}".encode()).hexdigest()

    async def confirmed_delivery(self, actor: User, session_id: str, body: NewMessage) -> bool:
        async with self.database.sessions() as db:
            session = await self.database.allowed_session(db, session_id, actor)
            if session.owner_id != actor.id or session.visibility != "private" or session.surface != "web":
                raise HTTPException(403, "Only the private conversation owner can check this delivery.")
            identity = self.command_identity(session_id, actor.id, body.request_key)
            receipt = await db.get(GoalReceipt, identity)
            return bool(receipt and receipt.session_id == session_id
                        and receipt.fingerprint == body.request_fingerprint(goal=True))

    async def resume_unplanned_child(
        self, db, session, goal, root, admission, binding, run, contract, *, actor: User | None = None,
    ):
        """Resume a failed repair before its child or after a refused source refresh.

        An expired immutable admission is never rewritten. A host-generated
        retry root continues from the same retained repair contract with a
        fresh admission and the currently repaired merge request head.
        """
        from app.integrations.gitlab import REFRESH_OPERATION

        from .acceptance_models import AcceptanceSubmission
        from .agent_graph_contracts import DeterministicNode, SubworkflowNode
        from .agent_graph_models import AgentGraphInvocation, AgentGraphReservation, AgentGraphVisit
        from .agent_graph_service import _admitted_manifest
        from .failure_diagnostics import FAILURE_KIND
        from .integrations.delivery_review_return import (
            record_review_repair_attempt,
            review_repair_authorization,
        )
        from .integrations.gitlab_issue_proof import _claim
        from .models import Event
        from .review_repair_contracts import review_repair_turn_key

        refused = HTTPException(409, "The failed repair has no safe unplanned child to resume.")
        current = datetime.now(UTC)
        if (not binding or not binding.generated or not binding.settled or not binding.contract_snapshot
                or binding.generation != goal.generation or binding.session_id != session.id
                or GoalContractSnapshot.model_validate_json(self.database.security.unseal(binding.contract_snapshot)) != contract
                or not run or run.state != "blocked" or root.status != "failed" or not root.finished_at
                or root.result is not None or root.result_accepted or root.result_fingerprint or root.deferred_results
                or not root.preparation or session.active_turn or session.status != "failed" or goal.acceptance_summary
                or session.surface != "web" or root.workflow_id != f"taskonaut-turn-{root.id}"
                or contract.terms.expired(current)
                or self.turn_tokens(root) or binding.decision or goal.turns < 1):
            raise refused
        authorization = await review_repair_authorization(self.database, db, root)
        if authorization is None:
            raise refused
        repair = authorization.contract
        visit = await db.get(AgentGraphVisit, (root.id, run.visit))
        definition, _ = _admitted_manifest(admission)
        node = definition.node(run.node_id)
        if (not visit or visit.node_id != node.id or visit.invocation_id or visit.plan
                or visit.plan_fingerprint or visit.output or visit.output_digest or visit.next_visit
                or visit.conversation_ref
                or await db.scalar(select(exists().where(AcceptanceSubmission.session_id == session.id)))
                or await db.scalar(select(exists().where(Turn.session_id == session.id, Turn.created_at > root.created_at)))):
            raise refused
        marker = await db.scalar(select(Event).where(
            Event.session_id == session.id, Event.turn_id == root.id, Event.kind == FAILURE_KIND,
            Event.identity == f"failure-diagnostics:{root.id}",
        ))
        try:
            chain = json.loads(self.database.security.unseal(marker.content))["exception_chain"] if marker else []
        except (InvalidToken, ValueError, TypeError, KeyError):
            raise refused from None
        marker_matches = bool(marker and marker.created_at >= visit.started_at and len(chain) == 2
                              and chain[0].get("type") == "ActivityError"
                              and chain[1].get("type") == "ApplicationError")
        planned = (
            marker_matches and not definition.uses_dag and isinstance(node, SubworkflowNode)
            and chain[0].get("activity_type") == "taskonaut_plan_subworkflow_v1"
            and chain[1].get("application_type") == "HTTPException"
        )
        refresh_refusal = (
            marker_matches and isinstance(node, DeterministicNode) and node.operation == REFRESH_OPERATION
            and chain[0].get("activity_type") == "taskonaut_execute_deterministic_node_v1"
            and chain[1].get("application_type") == "PermissionError"
        )
        if not planned and not refresh_refusal:
            raise refused
        if planned:
            if (await db.scalar(select(exists().where(AgentGraphInvocation.root_turn_id == root.id)))
                    or await db.scalar(select(exists().where(
                        AgentGraphReservation.turn_id == root.id, AgentGraphReservation.visit >= run.visit,
                    )))):
                raise refused
        elif (await db.scalar(select(exists().where(
                AgentGraphInvocation.root_turn_id == root.id,
                AgentGraphInvocation.parent_visit >= run.visit,
        ))) or await db.scalar(select(exists().where(
                AgentGraphReservation.turn_id == root.id, AgentGraphReservation.visit >= run.visit,
        )))):
            raise refused
        prepared = PREPARED_TURN.validate_json(self.database.security.unseal(root.preparation))
        scope = prepared.scope
        if (scope.turn_id != root.id or scope.session_id != session.id or scope.actor_id != goal.owner_id
                or scope.grants_key != goal.grants_key or scope.goal_contract != contract
                or scope.graph != self.database.graphs.pin(admission, node, run.visit)):
            raise refused
        effects = list(await db.scalars(select(Effect).where(Effect.turn_id == root.id).order_by(Effect.created_at)))
        from .connector_effects import load_evidence

        if planned:
            if (len(effects) != 2 or any(e.state != "confirmed" or not e.settled_at or e.settled_at > visit.started_at
                                         for e in effects)
                    or [load_evidence(self.database, e).binding.operation for e in effects]
                    != ["youtrack_issue_find_or_create", "youtrack_issue_claim"]):
                raise refused
        elif any(e.state not in ("confirmed", "not_dispatched") or not e.settled_at
                 or e.created_at >= visit.started_at for e in effects):
            raise refused
        live = await self.database.scope_grants(db, scope, session)
        claim = await _claim(self.database, db, live, session_id=session.id, turn_id=root.id,
                             actor_id=goal.owner_id, grants_key=goal.grants_key)
        if (not claim or claim["issue"] != repair.issue_id or claim["key"] != repair.issue_key
                or claim["project"] != repair.project or claim["grant"].id != repair.grant_id
                or claim["comment"] == repair.claim_comment_id):
            raise refused
        if refresh_refusal or current >= datetime.fromisoformat(admission.deadline):
            if actor is None or actor.id != goal.owner_id:
                actor = await db.get(User, goal.owner_id)
            if (actor is None or not actor.enabled or actor.auth_version != goal.auth_version
                    or session.owner_id != actor.id):
                raise refused
            if self.database.product_authority_enabled:
                grant = getattr(actor, "product_grant", None)
                if grant is None or grant.user_id != actor.id:
                    from .database import ProductTurnAuthority
                    from .product_identity import ProductGrant

                    authority = await db.get(ProductTurnAuthority, root.id)
                    if authority is None or authority.actor_id != actor.id:
                        raise refused
                    cast(Any, actor).product_grant = ProductGrant(
                        authority.actor_id, authority.authority_version,
                    )
            next_ordinal = authorization.attempt.ordinal + 1
            self.change(goal, "active")
            await db.flush()
            turn = await self.enqueue(
                db, actor, goal, review_repair_turn_key(repair.contract_id, next_ordinal),
                contract.objective, generated=True, review_repair=True,
                review_repair_contract=repair, review_repair_include_head=not refresh_refusal,
            )
            goal.source_turn_id = turn.id
            await record_review_repair_attempt(
                self.database, db, repair, turn, ordinal=next_ordinal, previous_turn_id=root.id,
            )
            goal.turns -= 1
            return True
        db.add(Event(session_id=session.id, turn_id=root.id, kind="plan_resume",
                     identity=f"plan-resume:{root.id}", content=self.database.security.seal({
                         "workflow": root.workflow_id, "fingerprint": root.request_fingerprint,
                         "visit": run.visit, "started_at": visit.started_at,
                         "finished_at": root.finished_at, "generation": goal.generation,
                     })))
        root.workflow_id = f"taskonaut-plan-resume-{root.id}"
        root.status, root.error, root.finished_at = "queued", None, None
        run.state, visit.started_at = "active", now()
        binding.settled = False
        goal.turns -= 1
        session.status, session.active_turn = "queued", root.id
        return True

    async def resume_folder_input(self, db: AsyncSession, actor: User, session: Session, goal: Goal) -> bool:
        """Fill a missing folder default once, before any external effect or submission."""
        from .acceptance_models import AcceptanceSubmission
        from .agent_graph_contracts import AgentGraphDefinition, AgentNode, InputBinding
        from .agent_graph_models import AgentGraphAdmission, AgentGraphRun
        from .agent_graph_service import _admitted_manifest
        from .integrations.youtrack_delivery import require_web_goal_input
        from .models import Event, SessionPreference

        if goal.status != "blocked" or not goal.source_turn_id:
            return False
        root = await db.get(Turn, goal.source_turn_id)
        if not root or root.session_id != session.id or root.actor_id != actor.id:
            return False
        admission = await db.get(AgentGraphAdmission, root.id)
        if not admission or admission.root_turn_id != root.id:
            return False
        graph = GraphReference(id=admission.graph_id, revision=admission.revision)
        profile = await self.folder_delivery(db, session, graph)
        contract = self.contract(goal)
        if not profile or not contract or profile[0] != contract.terms:
            return False
        origin_id = await self.folder_origin(db, root)
        owner_turn = await db.get(Turn, origin_id) if origin_id else root
        # The original command fingerprint includes the folder-bound target digest.
        original_command = NewMessage(
            request_key=owner_turn.request_key, prompt=f"/goal --budget none {contract.objective}",
            expected_visibility="private", graph=graph, delivery_intent=profile[1],
            parameters={"reviewed_delivery": True},
        )
        receipt = await db.get(GoalReceipt, self.command_identity(session.id, actor.id, owner_turn.request_key))
        if (not receipt or receipt.session_id != session.id
                or receipt.fingerprint != original_command.request_fingerprint(goal=True)):
            raise HTTPException(409, "The original folder and delivery request could not be verified.")
        binding = await db.get(GoalTurn, root.id)
        run = await db.get(AgentGraphRun, root.id)
        if origin_id:
            from .integrations.delivery_review_return import (
                record_review_repair_attempt,
                review_repair_authorization,
                review_repair_source,
            )
            from .review_repair_contracts import review_repair_turn_key, save_review_repair_contract

            if await review_repair_authorization(self.database, db, root) is not None:
                return await self.resume_unplanned_child(
                    db, session, goal, root, admission, binding, run, contract, actor=actor,
                )
            if (goal.turns != 2 or not root.request_key.startswith("folder-resume:")
                    or await db.scalar(select(exists().where(AcceptanceSubmission.session_id == session.id)))
                    or await db.scalar(select(exists().where(
                        Turn.session_id == session.id, Turn.id.not_in((origin_id, root.id)),
                    )))):
                raise HTTPException(409, "The stopped review cannot be resumed again.")
            await require_web_goal_input(self.database, db, actor, session, origin_id)
            repair = await review_repair_source(self.database, db, root, goal, actor, session, origin_id)
            self.change(goal, "active")
            await db.flush()
            await save_review_repair_contract(self.database, db, repair)
            turn = await self.enqueue(
                db, actor, goal, review_repair_turn_key(repair.contract_id, 1),
                contract.objective, generated=True, review_repair=True,
                review_repair_contract=repair, review_repair_include_head=True,
            )
            goal.source_turn_id = turn.id
            await record_review_repair_attempt(
                self.database, db, repair, turn, ordinal=1, previous_turn_id=root.id,
            )
            return True
        if (session.active_turn or goal.acceptance_summary or goal.turns != 1 or session.surface != "web"
                or not binding or binding.generated or not binding.settled or binding.generation != goal.generation
                or not binding.contract_snapshot or GoalContractSnapshot.model_validate_json(
                    self.database.security.unseal(binding.contract_snapshot)) != contract
                or root.parent_turn or root.status != "completed" or not root.result_accepted
                or not run or run.state != "completed"
                or await db.scalar(select(exists().where(Turn.session_id == session.id, Turn.id != root.id)))
                or await db.scalar(select(exists().where(Effect.session_id == session.id)))
                or await db.scalar(select(exists().where(AcceptanceSubmission.session_id == session.id)))):
            raise HTTPException(409, "This goal cannot resume from folder defaults after work has started.")
        await require_web_goal_input(self.database, db, actor, session, root.id)
        definition, _ = _admitted_manifest(admission)
        terminal, _ = await self.database.graphs.settled_terminal_visits(db, root.id, definition)
        if len(terminal) != 1 or not isinstance(terminal[0][0], AgentNode) or terminal[0][2].outcome != "blocked":
            raise HTTPException(409, "No verified blocked input is available.")
        current = await self.database.graphs.current(db, graph.id)
        if not current or current.revision <= graph.revision:
            raise HTTPException(409, "Publish the missing folder default before resuming.")
        current = await self.database.graphs.published(db, GraphReference(id=graph.id, revision=current.revision))
        published = AgentGraphDefinition.model_validate_json(current.definition)
        folder = await db.scalar(select(SessionPreference.folder).where(
            SessionPreference.session_id == session.id, SessionPreference.user_id == actor.id,
        ))
        fields = next((p for p in published.parameters if p.key == "creation_fields"), None)
        value = fields.folder_defaults.get(folder) if fields and folder else None
        original = next((p for p in definition.parameters if p.key == "creation_fields"), None)
        _, _, inputs = await self.database.graphs.inherited(db, root.id)
        if (not folder or not original or not isinstance(value, str) or not value.strip() or inputs.get("creation_fields") != ""
                or original.folder_defaults.get(folder) or inputs.get("reviewed_delivery") is not True
                or InputBinding(key="creation_fields") not in terminal[0][0].inputs.values()
                or published != definition.model_copy(update={"parameters": tuple(
                    p.model_copy(update={"folder_defaults": {**p.folder_defaults, folder: value}})
                    if p.key == "creation_fields" else p for p in definition.parameters
                )})):
            raise HTTPException(409, "Only the missing issue fields may change on this continuation.")
        self.change(goal, "active")
        await db.flush()
        turn = await self.enqueue(db, actor, goal, f"folder-resume:{root.id}", contract.objective,
                                  generated=True, creation_fields=value)
        goal.source_turn_id = turn.id
        db.add(Event(
            session_id=session.id, turn_id=turn.id, kind="folder_resume", identity=f"folder-resume:{turn.id}",
            content=self.database.security.seal({"origin": root.id, "fingerprint": turn.request_fingerprint,
                                                 "generation": goal.generation, "revision": current.revision}),
        ))
        return True

    async def folder_origin(self, db: AsyncSession, turn: Turn) -> str | None:
        from .integrations.delivery_review_return import review_repair_authorization
        from .models import Event

        authorization = await review_repair_authorization(self.database, db, turn)
        if authorization is not None:
            return authorization.contract.origin_turn_id
        if not turn.request_key.startswith("folder-resume:"):
            return None
        binding = await db.get(GoalTurn, turn.id)
        if not binding or not binding.generated:
            return None
        event = await db.scalar(select(Event).where(Event.identity == f"folder-resume:{turn.id}"))
        if not event or (event.kind, event.turn_id, event.session_id) != ("folder_resume", turn.id, turn.session_id):
            raise PermissionError("Missing folder continuation receipt.")
        pin = json.loads(self.database.security.unseal(event.content))
        origin = await db.get(Turn, pin["origin"])
        source = await db.get(GoalTurn, pin["origin"])
        if (not origin or origin.actor_id != turn.actor_id or origin.session_id != turn.session_id
                or not source or source.generated or not source.settled
                or binding.session_id != turn.session_id or source.session_id != turn.session_id
                or not source.contract_snapshot or not binding.contract_snapshot
                or self.database.security.unseal(source.contract_snapshot)
                != self.database.security.unseal(binding.contract_snapshot)
                or binding.generation != pin["generation"] or source.generation != binding.generation
                or turn.request_key != f"folder-resume:{origin.id}" or turn.request_fingerprint != pin["fingerprint"]):
            raise PermissionError("Invalid folder continuation receipt.")
        return origin.id

    async def command(
        self, actor: User, session_id: str, body: NewMessage, *, chat_launch: bool = False,
    ) -> dict[str, Any]:
        if body.youtrack_issue is not None:
            raise HTTPException(422, "YouTrack issue scope is not supported for goal commands.")
        principal = getattr(actor, "product_principal", None)
        if principal is not None and getattr(principal, "machine", False):
            # A goal is a durable continuation outside the typed execution
            # delegation; machine principals must not create one.
            raise HTTPException(403, "Machine principals use execution delegations, not session goals.")
        action, objective, budget = parse_command(body.prompt)
        if body.model is not None:
            raise HTTPException(422, "Use selection (model and optional effort), not a model-only goal command.")
        if action != "set" and (body.graph is not None or body.selection is not None or body.parameters is not None):
            raise HTTPException(422, "A goal's graph and model selection are pinned by its initial root; start a new goal to replace them.")
        if body.engineering_contract is not None:
            if action not in {"set", "edit"}:
                raise HTTPException(422, "Contract terms belong only to goal set/edit commands.")
            if body.engineering_contract.expired(datetime.now(UTC)):
                raise HTTPException(422, "The engineering goal deadline must be in the future.")
        if body.reply_to or (body.attachments and action != "set"):
            raise HTTPException(422, "Attach files when starting a goal; send goal controls separately from files and question answers.")
        identity = self.command_identity(session_id, actor.id, body.request_key)
        fingerprint = body.request_fingerprint(goal=True)
        async with self.database._admission_session(None) as db:
            session = await self.lock(db, actor, session_id)
            if body.expected_visibility is not None and body.expected_visibility != session.visibility:
                raise HTTPException(409, "Conversation access changed. Review the audience before sending.")
            if session.owner_id != actor.id:
                raise HTTPException(403, "Only the conversation owner can control its goal.")
            if session.surface != "web" or await db.get(SwarmMember, session_id) or await db.get(DelegatedSession, session_id):
                raise HTTPException(409, "Use /goal in an ordinary web conversation.")
            previous = await db.get(GoalReceipt, identity)
            if previous is not None:
                if previous.fingerprint != fingerprint:
                    raise HTTPException(409, "This request identity already belongs to another goal command.")
                return json.loads(self.database.security.unseal(previous.result))
            goal = await db.get(Goal, session_id, populate_existing=True)
            turn: Turn | None = None
            if action == "view":
                return {"goal": self.view(goal), "help": HELP}
            if action in {"set", "resume", "edit"}:
                from .session_visibility import require_new_turn_access
                await require_new_turn_access(db, session)
            if action in {"edit", "pause", "resume", "clear"}:
                if body.goal_generation is None or body.goal_status is None:
                    raise HTTPException(422, "Refresh the goal and supply its generation and status before controlling it.")
                if goal is None or goal.generation != body.goal_generation or goal.status != body.goal_status:
                    raise HTTPException(409, "The goal changed. Refresh it, review your draft and explicitly retry.")
            if session.archived and action in {"set", "resume"}:
                raise HTTPException(409, "Unarchive the conversation before starting or resuming a goal.")
            if action == "set":
                from .agent_graph_instance import chat_instance, review_instance

                instance = await chat_instance(self.database, db, session_id) if chat_launch else None
                completion = body.engineering_contract is not None and body.engineering_contract.review_completion is not None
                if completion:
                    if goal is None or goal.status != "complete" or session.active_turn is not None:
                        raise HTTPException(409, "Complete the original source goal before verifying its deployment.")
                    instance = await review_instance(self.database, db, instance, body)
                if goal is not None:
                    if goal.status not in {"complete", "cleared"}:
                        await self.halt(db, session, goal)
                    # Preserve the label on goals created before provenance was recorded.
                    if goal.source_turn_id:
                        await self.mark_source(db, goal.source_turn_id)
                if instance is not None:
                    instance.check_request(body)
                    if instance.inputs.youtrack_issue:
                        raise HTTPException(422, "YouTrack issue scope is not supported for goal commands.")
                revision, manifest, entry_id = await self.database.graphs.resolve(
                    db, actor, None if completion else session_id, instance.graph if instance else body.graph,
                    instance.selection if instance else body.selection,
                )
                if completion:
                    from .agent_graph_contracts import ConditionNode, InputBinding
                    from .agent_graph_service import REVIEW_COMPLETION_INPUT

                    entry = manifest.node(entry_id)
                    if (not isinstance(entry, ConditionNode)
                            or InputBinding(key=REVIEW_COMPLETION_INPUT) not in entry.inputs.values()):
                        raise HTTPException(409, "The selected process has no deployment review route.")
                if chat_launch:
                    from .agent_graph_connections import resolve_process_connections

                    context = await self.database.execution_context(db, session)
                    grants = await resolve_process_connections(
                        self.database, db, actor, revision, manifest, context,
                        initial_ids=instance.connection_ids if instance else None, youtrack_issue=None,
                    )
                    if body.connections and set(body.connections) != {g.id for g in grants}:
                        raise HTTPException(422, "Chat connections are determined by the selected process.")
                else:
                    grants = await self.database.resolve_grants(
                        db, actor.id, body.connections, shared_session=session.visibility == "shared", surface=session.surface,
                    )
                terms = body.engineering_contract
                graph = GraphReference(id=revision.graph_id, revision=revision.revision)
                if body.delivery_intent is not None:
                    if (not chat_launch or terms is not None or instance is not None or goal is not None
                            or body.expected_visibility != "private"
                            or body.graph != graph or session.active_turn is not None
                            or await db.scalar(select(exists().where(Turn.session_id == session.id)))):
                        raise HTTPException(409, "Folder delivery requires a new private goal.")
                    binding = await self.folder_delivery(db, session, graph)
                    if binding is None or binding[1] != body.delivery_intent:
                        raise HTTPException(409, "Delivery terms changed. Review the current project and branch.")
                    terms = binding[0]
                model = manifest.record_model(self.database.settings.default_model)
                goal, turn = await self.start(
                    db, actor, session, goal, objective=objective, model=model, grants=grants,
                    terms=terms, budget=budget, request_key=body.request_key,
                    attachments=body.attachments, graph=graph,
                    selection=body.selection, parameters=body.parameters, chat_launch=chat_launch,
                )
            else:
                if goal is None or goal.status == "cleared":
                    raise HTTPException(409, "There is no goal in this conversation. " + HELP)
                if action == "pause":
                    await self.pause_continuation(db, goal, "Paused by you.")
                    await self.halt(db, session, goal, keep_queued=True)
                elif action == "clear":
                    self.change(goal, "cleared")
                    await self.halt(db, session, goal)
                elif action == "edit":
                    if body.engineering_contract is not None and body.engineering_contract.review_completion is not None:
                        raise HTTPException(422, "Start a new deployment goal to complete a tracker review.")
                    if goal.contract_terms is not None and body.engineering_contract is None:
                        raise HTTPException(422, "Editing an engineering goal requires explicit contract terms.")
                    if body.engineering_contract is not None:
                        grants = await self.database.resolve_grants(
                            db, actor.id, json.loads(goal.connections),
                            shared_session=session.visibility == "shared", surface=session.surface,
                        )
                        self.bind_targets(body.engineering_contract, session.id, grants)
                    # Fence stale tool results before replacing the objective.
                    active = goal.status == "active"
                    await self.halt(db, session, goal)
                    goal.generation += 1
                    goal.objective = self.database.security.seal(objective)
                    goal.contract_terms = self.database.security.seal(body.engineering_contract.model_dump_json()) if body.engineering_contract else None
                    if re.match(r"^/goal\s+edit\s+--budget\s", body.prompt.strip()):
                        goal.token_budget = budget
                    goal.blocked_count, goal.blocker = 0, ""
                    self.change(goal, "active" if active else "paused",
                                "Goal updated." if active else "Goal updated. Resume when ready.")
                elif action == "resume":
                    contract = self.contract(goal)
                    if contract is not None and contract.terms.expired(datetime.now(UTC)):
                        raise HTTPException(409, "The engineering goal deadline expired. Edit its terms before resuming.")
                    if goal.status == "complete":
                        raise HTTPException(409, "This goal is complete. Set a new objective with /goal.")
                    await self.saved_actor(db, goal)
                    if goal.token_budget is not None and goal.tokens_used >= goal.token_budget:
                        raise HTTPException(409, "The token budget is exhausted. Edit the goal with a larger --budget.")
                    if goal.status != "active":
                        # Admission can precede active_turn ownership. Preserve
                        # every pending goal input, including queued objectives,
                        # deferred replies and steering, until it has settled.
                        pending = await db.scalar(select(GoalTurn.turn_id).join(
                            Turn, Turn.id == GoalTurn.turn_id,
                        ).where(
                            GoalTurn.session_id == session_id, GoalTurn.generation == goal.generation,
                            Turn.status.in_(BUSY),
                        ).limit(1))
                        if pending is None and not (
                            chat_launch and await self.resume_folder_input(db, actor, session, goal)
                        ):
                            goal.generation += 1
                        goal.blocked_count, goal.blocker = 0, ""
                        self.change(goal, "active")
            await db.flush()
            result: dict[str, Any] = {"goal": self.view(goal)}
            if result["goal"] is not None:
                result["goal"]["elapsed_seconds"] = await self.elapsed_seconds(db, goal)
            if turn is not None:
                from .api import turn_view
                result.update(turn_view(turn))
            db.add(GoalReceipt(
                id=identity, session_id=session_id, fingerprint=fingerprint,
                result=self.database.security.seal(json.dumps(result)),
            ))
            return result

    async def start(
        self, db: AsyncSession, actor: User, session: Session, goal: Goal | None, *,
        objective: str, model: str, grants: list[Grant], terms: EngineeringGoalTerms | None,
        budget: int | None, request_key: str, graph: GraphReference,
        attachments: list[str] | None = None, selection: ModelSelection | None = None,
        parameters: LaunchParameters | None = None, chat_launch: bool = False,
        source_turn_id: str | None = None,
        trusted_graph: bool = False,
    ) -> tuple[Goal, Turn]:
        """Start a goal and its native turn in the caller's admission transaction."""
        if terms is not None:
            if terms.plays_push_checks and (
                source_turn_id is not None or session.visibility != "private" or session.surface != "web"
                or session.owner_id != actor.id
            ):
                raise HTTPException(422, "Post-merge checks require the owner's private web goal.")
            self.bind_targets(terms, session.id, grants)
            if terms.review_completion is not None:
                from .integrations.youtrack_delivery import review_completion_source

                if goal is None or source_turn_id is not None or not chat_launch:
                    raise HTTPException(422, "Complete a review from its original private conversation.")
                try:
                    source, _, _ = await review_completion_source(
                        self.database, db, session.id, actor, terms, grants, goal.generation + 1,
                    )
                    if source.row.generation != goal.generation or goal.status != "complete":
                        raise PermissionError("The reviewed source goal is no longer current.")
                except (PermissionError, ValueError, TypeError, KeyError, OSError, InvalidToken) as error:
                    raise HTTPException(409, "The original source review or deployment binding is unavailable.") from error
        if goal is None:
            goal = Goal(session_id=session.id, generation=1)
            db.add(goal)
        else:
            goal.generation += 1
        goal.owner_id, goal.auth_version = actor.id, actor.auth_version
        goal.objective, goal.model = self.database.security.seal(objective), model
        goal.contract_terms = self.database.security.seal(terms.model_dump_json()) if terms else None
        goal.connections = json.dumps([grant.id for grant in grants])
        goal.grants_key = RunScope(session.id, "", actor.id, model, grants).grants_key
        goal.token_budget, goal.tokens_used, goal.turns = budget, 0, 0
        goal.blocked_count, goal.blocker, goal.source_turn_id = 0, "", None
        goal.created_at = now()
        self.change(goal, "active")
        await db.flush()
        turn = await self.enqueue(
            db, actor, goal, request_key, objective, generated=False, attachments=attachments,
            graph=graph, selection=selection, parameters=parameters, chat_launch=chat_launch,
            trusted_graph=trusted_graph,
            review_completion_root=terms is not None and terms.review_completion is not None,
        )
        goal.source_turn_id = source_turn_id or turn.id
        await self.mark_source(db, turn.id)
        return goal, turn

    async def saved_actor(self, db: AsyncSession, goal: Goal) -> User:
        actor = await db.get(User, goal.owner_id, populate_existing=True)
        source = await db.get(Turn, goal.source_turn_id) if goal.source_turn_id else None
        if actor is None or not actor.enabled or actor.auth_version != goal.auth_version or source is None:
            raise HTTPException(403, "The goal's original requester access changed. Clear it and set a new goal.")
        try:
            # A tick must not block on the live gateway catalog: the goal's
            # model was admitted from the declared route policy, and the later
            # model request fails closed if that catalog no longer lists it.
            route = self.database.settings.policy_route(goal.model)
            route.authorize(actor.role)
        except (ValueError, PermissionError) as error:
            raise HTTPException(403, "The goal's original model/account is no longer authorized.") from error
        grant = await self.database._saved_product_grant(db, source)
        if grant is not None:
            cast(Any, actor).product_grant = grant
        await self.database._check_product_turn(db, source, grant)
        session = await self.database.allowed_session(db, goal.session_id, actor)
        grants = await self.database.resolve_grants(
            db, actor.id, json.loads(goal.connections),
            shared_session=session.visibility == "shared", surface=session.surface,
        )
        scope = RunScope(session.id, source.id, actor.id, goal.model, grants, session.visibility, session.surface)
        if scope.grants_key != goal.grants_key:
            raise HTTPException(403, "The goal's original account permissions changed. Clear it and set a new goal.")
        if session.workspace and session.workspace_scope != scope.workspace_key:
            raise HTTPException(403, "The goal's original computer account context changed. Clear it and set a new goal.")
        return actor

    async def bind(self, db: AsyncSession, turn: Turn, *, resumed_from: str | None = None) -> None:
        goal = await db.get(Goal, turn.session_id, populate_existing=True)
        if resumed_from is not None:
            previous = await db.get(GoalTurn, resumed_from)
            if previous is None:
                # An answer cannot acquire a goal that was added after the request.
                return
            if goal is None or goal.generation != previous.generation or goal.status not in {"active", "paused"}:
                raise HTTPException(409, "The pending request's goal was superseded.")
            admitted = GoalContractSnapshot.model_validate_json(
                self.database.security.unseal(previous.contract_snapshot)
            ) if previous.contract_snapshot else None
            if admitted != self.contract(goal):
                raise HTTPException(409, "The pending request's goal contract changed.")
        if goal is None:
            return
        if goal.status != "active":
            previous = await db.get(GoalTurn, resumed_from) if resumed_from and goal.status == "paused" else None
            if previous is None or previous.generation != goal.generation:
                return
            # Accepting an answer preserves the paused goal's input; it does
            # not authorize dispatch until the owner resumes the goal.
        if (
            turn.actor_id != goal.owner_id or turn.model != goal.model
            or set(json.loads(turn.connections)) != set(json.loads(goal.connections))
        ):
            await self.pause_continuation(
                db, goal, "The requester, model, or selected accounts changed. "
                "The current turn can finish; automatic continuation is paused. Resume with the original context.",
            )
            return
        contract = self.contract(goal)
        if contract is not None and contract.terms.expired(datetime.now(UTC)):
            raise HTTPException(409, "The engineering goal deadline expired. Edit its terms before admitting more work.")
        if contract is not None:
            await self.database.acceptance.supersede_input(db, goal, turn.id)
        db.add(GoalTurn(
            turn_id=turn.id, session_id=goal.session_id, generation=goal.generation,
            contract_snapshot=self.database.security.seal(contract.model_dump_json()) if contract else None,
        ))

    async def authorize(
        self, db: AsyncSession, turn: Turn, *, depth: int = 0, observe_ended_turn: bool = False,
    ) -> Goal | None:
        binding = await db.get(GoalTurn, turn.id)
        if binding is None:
            link = await db.get(DelegatedSession, turn.session_id)
            if link is not None:
                if depth >= 2:
                    raise PermissionError("The delegated goal ancestry exceeds its admission limit.")
                parent = await db.get(Turn, link.parent_turn_id)
                if parent is None or parent.preparation is None:
                    raise PermissionError("The delegated task has no admitted parent preparation.")
                original = PREPARED_TURN.validate_json(self.database.security.unseal(parent.preparation))
                if original.scope.goal_contract is not None:
                    if (parent.status == "stopped" and not observe_ended_turn) or turn.actor_id != original.scope.actor_id:
                        raise PermissionError("The delegated engineering requester or parent authority changed.")
                    goal = await self.authorize(db, parent, depth=depth + 1, observe_ended_turn=observe_ended_turn)
                    if goal is None or self.contract(goal) != original.scope.goal_contract:
                        raise PermissionError("The delegated engineering contract was superseded.")
                    parent_session = await db.get(Session, parent.session_id)
                    if parent_session is None or parent_session.deleted:
                        raise PermissionError("The engineering parent session is unavailable.")
                    current = await self.database.scope_grants(db, original.scope, parent_session)
                    if current != original.scope.grants:
                        raise PermissionError("The engineering parent's original grants changed.")
                    return goal
            return None
        goal = await db.get(Goal, binding.session_id, populate_existing=True)
        actor = await db.get(User, turn.actor_id, populate_existing=True)
        if (
            goal is None or actor is None or not actor.enabled
            or (not observe_ended_turn and goal.status not in {"active", "paused"})
            or goal.generation != binding.generation
            or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
        ):
            raise PermissionError("This goal execution was superseded or lost its requester authority.")
        # Native turn/session status enforces explicit Pause and Stop. A paused
        # continuation alone does not revoke a turn already admitted to run.
        # An explicit requester observation cannot resume execution or mutate the
        # provider. Pause, failure and execution deadlines must not prevent it
        # from discovering the result of an already claimed operation.
        if not observe_ended_turn:
            self.check_deadline(goal)
        contract = self.contract(goal)
        admitted = GoalContractSnapshot.model_validate_json(self.database.security.unseal(binding.contract_snapshot)) if binding.contract_snapshot else None
        if admitted != contract:
            raise PermissionError("The admitted engineering goal contract changed. Reauthorization is required.")
        return goal

    async def invalidate_for_guidance(self, db: AsyncSession, turn: Turn) -> None:
        """New steering supersedes an earlier report under the admission session fence."""
        if turn.parent_turn is not None:
            goal = await db.get(Goal, turn.session_id)
            if goal is not None:
                await self.database.acceptance.supersede_input(db, goal, turn.id)
            await db.execute(update(GoalTurn).where(
                GoalTurn.turn_id == turn.parent_turn,
            ).values(decision=None, evidence=""))

    async def acceptance_input_frontier(self, db: AsyncSession, turn_id: str) -> str:
        """Retain admitted guidance order after accepted answers consume its status.

        The database's steering-admission event order is authoritative, including
        promotion of an older queued message. Consuming guidance cannot restore
        a prior input's acceptance authority.
        """
        order = self.database.guidance_order()
        return await db.scalar(select(Turn.id).where(
            Turn.parent_turn == turn_id, order.is_not(None),
        ).order_by(order.desc()).limit(1)) or turn_id

    async def acceptance_owner_direction(self, db: AsyncSession, scope: RunScope, input_id: str) -> dict[str, Any]:
        """Retain owner inputs only, not model reports or the parent conversation."""
        if scope.goal_contract is None or input_id != await self.acceptance_input_frontier(db, scope.turn_id):
            raise PermissionError("Owner direction must bind the current authenticated input frontier.")
        from .acceptance_contracts import DeliveryAcceptancePolicy

        policy = scope.goal_contract.terms.acceptance_policy
        if isinstance(policy, DeliveryAcceptancePolicy) and policy.review_return is not None:
            from .integrations.delivery_review_return import REPAIR_PREFIX, repair_pin

            turn = await db.get(Turn, scope.turn_id)
            if turn and turn.request_key.startswith(REPAIR_PREFIX) and await repair_pin(self.database, db, turn):
                if input_id != turn.id:
                    raise PermissionError("A review return cannot replace the original owner direction.")
                _, original = await self.database.acceptance.load(db, turn.request_key.removeprefix(REPAIR_PREFIX))
                direction = await self.database.acceptance.owner_direction(original)
                return {**direction, "generation": scope.goal_contract.generation,
                        "frontier_input_id": input_id, "origin_turn_id": turn.id}
        origin_id = scope.turn_id
        current = await db.get(Turn, scope.turn_id)
        if current:
            origin_id = await self.folder_origin(db, current) or scope.turn_id
        order = self.database.guidance_order()
        admitted = (await db.execute(select(Turn, Message).join(
            GoalTurn, GoalTurn.turn_id == Turn.id,
        ).join(Message, Message.turn_id == Turn.id).where(
            GoalTurn.session_id == scope.session_id, GoalTurn.generation == scope.goal_contract.generation,
            Turn.session_id == scope.session_id, Message.session_id == scope.session_id,
            Turn.actor_id == scope.actor_id, Message.author_id == scope.actor_id, Message.role == "user",
            Message.identity == "user:" + Turn.id,
            or_(Turn.id == origin_id, order.is_not(None)),
        ).order_by(order.asc().nulls_first()))).all()
        if input_id != scope.turn_id and not any(turn.id == input_id for turn, _ in admitted):
            raise PermissionError("The submitted frontier has no admitted owner-authored direction.")
        # Preserve canonical guidance order within prior/current turns, while
        # placing the current owner root input after earlier turns' directions.
        admitted = sorted(admitted, key=lambda pair: (
            1 if pair[0].id == scope.turn_id else 2 if pair[0].parent_turn == scope.turn_id else 0
        ))
        return {
            "session_id": scope.session_id, "generation": scope.goal_contract.generation,
            "frontier_input_id": input_id, "origin_turn_id": scope.turn_id,
            "objective": scope.goal_contract.objective,
            "owner_inputs": [{"input_id": turn.id, "parent_turn_id": turn.parent_turn,
                              "text": self.database.security.unseal(message.content).decode()}
                             for turn, message in admitted],
        }

    async def enqueue(
        self, db: AsyncSession, actor: User, goal: Goal, key: str, prompt: str, *, generated: bool,
        attachments: list[str] | None = None,
        graph: GraphReference | None = None, selection: ModelSelection | None = None,
        parameters: LaunchParameters | None = None, chat_launch: bool = False,
        trusted_graph: bool = False,
        review_completion_root: bool = False,
        creation_fields: str | None = None,
        review_repair: bool = False,
        review_repair_contract: ReviewRepairContract | None = None,
        review_repair_include_head: bool = True,
    ) -> Turn:
        if generated and attachments is None:
            attachments = await self.initial_attachments(db, goal)
        if goal.source_turn_id:
            graph, selection, parameters = await self.database.graphs.inherited(db, goal.source_turn_id)
            if creation_fields is not None:
                parameters = {**parameters, "creation_fields": creation_fields}
            if review_repair_contract is not None:
                parameters = continuation_parameters(
                    parameters, review_repair_contract, stopped=review_repair_include_head,
                )
        turn = await self.database.submit(
            actor, goal.session_id, NewMessage(
                prompt=prompt, request_key=key, graph=graph, selection=selection, connections=json.loads(goal.connections),
                attachments=attachments or [], parameters=parameters or None,
            ),
            db=db, chat_launch=chat_launch, trusted_graph=trusted_graph,
            selection_is_retained=bool(goal.source_turn_id),
            review_completion_root=review_completion_root,
            review_repair=review_repair or review_repair_contract is not None,
        )
        await db.flush()
        binding = await db.get(GoalTurn, turn.id)
        assert binding is not None
        binding.generated = generated
        if generated:
            await db.execute(update(Message).where(
                Message.turn_id == turn.id, Message.role == "user",
            ).values(role="system", author_id=None, identity=f"goal:{turn.id}"))
        return turn

    async def initial_attachments(self, db: AsyncSession, goal: Goal) -> list[str]:
        """Retain original inputs across edits and context resets without repeating them every turn."""
        session = await db.get(Session, goal.session_id)
        source = select(TurnImage.upload_id).where(
            TurnImage.turn_id == goal.source_turn_id,
        ).order_by(TurnImage.position)
        if session and (
            session.conversation and session.last_actor_id == goal.owner_id
            and session.last_model == goal.model and session.last_grants == goal.grants_key
        ):
            delivered = select(TurnImage.upload_id).join(Turn, Turn.id == TurnImage.turn_id).join(
                GoalTurn, GoalTurn.turn_id == Turn.id,
            ).where(
                GoalTurn.session_id == goal.session_id, Turn.created_at >= goal.created_at,
                Turn.result_accepted.is_(True),
            )
            source = source.where(TurnImage.upload_id.not_in(delivered))
        return list(await db.scalars(source))

    async def tick(self, session_id: str) -> None:
        # Merely inspecting an active goal must not wake this dispatcher again.
        # enqueue/submit emits a wake-up only when a new turn is admitted.
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with self.database.sessions.begin() as db:
                    return await self._tick_in(db, session_id)
            except _GoalAuthorizationRace as race:
                last_error = race.error
                if attempt < 2:
                    # The terminal delivery child is committed just before this
                    # tick; its fresh session/authority or a concurrent writer
                    # can briefly refuse the first admission. A new transaction
                    # is required because a refused admission can leave the
                    # previous transaction unable to authorize again.
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
            except HTTPException as error:
                if error.status_code == 409 and "source model route" in str(error.detail):
                    await self._block_continuation_failure(session_id, str(error.detail))
                    return
                raise
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, session_id)
            if goal is None or goal.status != "active":
                return
            # Use the same session fence even when the saved actor was revoked.
            await db.execute(update(Session).where(
                Session.id == session_id,
            ).values(revision=Session.revision + 1))
            await db.refresh(goal)
            if goal.status == "active":
                self.change(goal, "blocked", "Requester or account access changed. Clear the goal and start again.")
            logger.warning("Goal tick authorization failed for %s: %s", session_id, last_error)

    async def _block_continuation_failure(self, session_id: str, reason: str) -> None:
        """A permanent inherited-route failure blocks once instead of Temporal retrying forever."""
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, session_id)
            if goal is None or goal.status != "active":
                return
            await db.execute(update(Session).where(
                Session.id == session_id,
            ).values(revision=Session.revision + 1))
            await db.refresh(goal)
            if goal.status == "active":
                self.change(goal, "blocked", f"Goal continuation blocked: {reason}")
            logger.warning("Goal continuation blocked for %s: %s", session_id, reason)

    async def _newer_owner_input(self, db: AsyncSession, goal: Goal, turn: Turn) -> str | None:
        return await db.scalar(select(Turn.id).join(
            GoalTurn, GoalTurn.turn_id == Turn.id,
        ).where(
            GoalTurn.session_id == goal.session_id, GoalTurn.generation == goal.generation,
            GoalTurn.generated.is_(False), Turn.created_at > turn.created_at,
            Turn.status != "stopped",
            or_(Turn.status != "included", Turn.parent_turn.is_distinct_from(turn.id)),
        ).limit(1))

    async def _blocked_delivery_graph_cause(self, db: AsyncSession, turn: Turn) -> str | None:
        """Fence delivery on verified root outcomes without exposing private evidence."""
        from .agent_graph_contracts import AgentNode, EvidenceGateNode
        from .agent_graph_models import AgentGraphAdmission, AgentGraphRun
        from .agent_graph_result import read_result_receipt
        from .agent_graph_service import _admitted_manifest

        admission = await db.get(AgentGraphAdmission, turn.id)
        if admission is None or admission.root_turn_id != turn.id:
            return None
        run = await db.get(AgentGraphRun, turn.id)
        if run is None:
            return "The root graph has no verified run. Inspect it before resuming."
        try:
            definition, _ = _admitted_manifest(admission)
            receipt = await read_result_receipt(db, self.database, turn.id)
            if run.state != "completed" or (receipt is not None and receipt.state != "satisfied"):
                return "The root graph did not complete successfully. Inspect it before resuming."
            terminal, _ = await self.database.graphs.settled_terminal_visits(db, turn.id, definition)
            if definition.uses_dag and not terminal:
                return "The root graph result could not be verified. Inspect it before resuming."
        except (PermissionError, ValueError, TypeError):
            return "The root graph result could not be verified. Inspect it before resuming."
        for node, _visit, output in terminal:
            if (isinstance(node, EvidenceGateNode) and output.outcome == node.blocked_outcome
                    or isinstance(node, AgentNode) and output.outcome == "blocked"):
                return "The root graph ended with a blocked outcome. Inspect it before resuming."
        return None

    async def _tick_in(self, db: AsyncSession, session_id: str) -> None:
        goal = await db.get(Goal, session_id)
        if goal is None or goal.status != "active":
            return
        try:
            actor = await self.saved_actor(db, goal)
            session = await self.lock(db, actor, session_id)
            await db.refresh(goal)
            if goal.status != "active":
                return
            await self.saved_actor(db, goal)
        except (HTTPException, PermissionError) as error:
            raise _GoalAuthorizationRace(error) from error
        goal.checked_at = now()
        contract = self.contract(goal)
        if contract is not None and contract.terms.expired(datetime.now(UTC)):
            self.change(goal, "blocked", "The engineering goal deadline expired. Owner reauthorization is required.")
            await self.halt(db, session, goal)
            return
        if session.deleted or session.archived:
            await self.pause_continuation(db, goal, "The conversation was archived or deleted.")
            return
        if not session.active_turn and await db.scalar(select(Effect.id).where(
            Effect.session_id == session_id, Effect.state == "pending",
        ).limit(1)):
            self.change(goal, "blocked", "An external action has an unconfirmed outcome. Resolve it before resuming.")
            return
        settled = (await db.execute(select(GoalTurn, Turn).join(
            Turn, Turn.id == GoalTurn.turn_id,
        ).where(
            GoalTurn.session_id == session_id, GoalTurn.settled.is_(False),
            Turn.status.not_in(BUSY),
        ).order_by(Turn.created_at, Turn.id))).all()
        for binding, turn in settled:
            binding.settled = True
            if turn.created_at >= goal.created_at:
                goal.tokens_used += self.turn_tokens(turn)
            # Edits/resume cannot give old decisions authority over the new objective.
            if binding.generation != goal.generation:
                continue
            if turn.status in {"included", "resumed"}:
                continue
            if turn.status == "stopped" and binding.decision == "paused":
                continue
            goal.turns += 1
            if turn.status != "completed" or not turn.result_accepted:
                self.change(goal, "blocked", "The last execution stopped or failed. Inspect it before resuming.")
                return
            if goal.token_budget is not None and goal.tokens_used >= goal.token_budget:
                self.change(goal, "budget_limited", "The goal's token budget was reached.")
                return
            if contract is not None:
                from .acceptance_contracts import DeliveryAcceptancePolicy

                if isinstance(contract.terms.acceptance_policy, DeliveryAcceptancePolicy):
                    if await self.database.acceptance.pending_for_goal(db, goal) is not None:
                        return
                    if await self._newer_owner_input(db, goal, turn) is None:
                        blocked = await self._blocked_delivery_graph_cause(db, turn)
                        if blocked is not None:
                            self.change(goal, "blocked", blocked)
                            if contract.terms.acceptance_policy.review_return is not None:
                                from .integrations.delivery_review_return import admit_handoff_release

                                await admit_handoff_release(self.database, db, goal, turn, actor, session)
                            return
            if binding.decision == "complete":
                # Included steering was handled by this accepted result.
                # Admission already invalidated any report made before
                # that guidance, including an older queued "Send now".
                newer = await self._newer_owner_input(db, goal, turn)
                if newer is None:
                    if contract is not None:
                        if await self.database.acceptance.pending_for_turn(db, turn.id) is not None:
                            return
                        # Model-authored phase/evidence cannot bypass candidate
                        # admission or mint provider/reviewer receipts.
                        self.change(
                            goal, "blocked",
                            f"Trusted {contract.terms.acceptance_phase} acceptance candidate submission and receipts are missing. "
                            "The root run must retain a candidate under owner-authored acceptance policy. "
                            "Resuming or supplying model-authored verification text cannot satisfy this gate.",
                        )
                        return
                    self.change(goal, "complete", self.database.security.unseal(binding.evidence).decode())
                    return
            if binding.decision == "blocked":
                evidence = self.database.security.unseal(binding.evidence).decode()
                key = hashlib.sha256(" ".join(evidence.lower().split()).encode()).hexdigest()
                goal.blocked_count = goal.blocked_count + 1 if goal.blocker == key else 1
                goal.blocker = key
                if goal.blocked_count >= 3:
                    self.change(goal, "blocked", evidence)
                    return
            else:
                goal.blocked_count, goal.blocker = 0, ""
        if session.active_turn or await db.scalar(select(Turn.id).where(
            Turn.session_id == session_id, Turn.status.in_(BUSY),
        ).limit(1)):
            return
        if await self.database.acceptance.pending_for_goal(db, goal) is not None:
            return
        if contract is not None and getattr(contract.terms.acceptance_policy, "review_return", None) is not None:
            from .integrations.delivery_review_return import is_review_repair_turn

            source = await db.get(Turn, goal.source_turn_id)
            if source and await is_review_repair_turn(self.database, db, source):
                self.change(goal, "blocked", "The review repair ended without an accepted delivery.")
                return
        if goal.token_budget is not None and goal.tokens_used >= goal.token_budget:
            self.change(goal, "budget_limited", "The goal's token budget was reached.")
            return
        if self.database.product_drain is not None and not await self.database.product_drain.admit(db):
            return
        objective = self.database.security.unseal(goal.objective).decode()
        await self.enqueue(
            db, actor, goal, f"goal:{goal.generation}:{goal.turns}",
            "[Host-generated goal continuation; not a new human request.]\n"
            f"Continue pursuing the existing goal:\n{objective}\n\n"
            "Read get_goal and the latest human guidance. Continue useful unfinished work. "
            "When verified complete, call update_goal(status='complete', evidence=...) and report the result. "
            "Do not invent new work, repeat uncertain external actions, or stop merely because a turn ended.",
            generated=True,
        )

    async def reconcile(self, limit: int = 20) -> None:
        async with self.database.sessions() as db:
            pending = list(await db.scalars(select(Goal.session_id).join(
                Session, Session.id == Goal.session_id,
            ).where(
                Goal.status == "active", Session.active_turn.is_(None),
            ).order_by(Goal.checked_at, Goal.session_id).limit(limit)))
        for session_id in pending:
            await self.tick(session_id)


def dispatchable():
    """Keep paused user inputs queued; already admitted turns use native authority."""
    return ~exists(select(GoalTurn.turn_id).where(GoalTurn.turn_id == Turn.id)) | exists(
        select(GoalTurn.turn_id).join(Goal, Goal.session_id == GoalTurn.session_id).join(
            Session, Session.id == Goal.session_id,
        ).where(
            GoalTurn.turn_id == Turn.id, GoalTurn.generation == Goal.generation, Goal.status == "active",
            Session.archived.is_(False), Session.deleted.is_(False),
        )
    )
