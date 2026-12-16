"""Execute canonical connectors with invocation-local helpers and current authority."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from app.connector_errors import ConnectorError
from app.connectors import (
    CONTEXT_OPERATIONS,
    SCOPED_ADAPTERS,
    TOOLS,
    VICTORIALOGS_INFERENCE_STREAM,
    dispatch_authorization,
    fenced_transport,
)
from app.db import database as source_database
from app.gitlab import PREPARE_COMMIT_OPERATION, prepare_commit
from app.infrastructure_connections import INFRASTRUCTURE_WRITE_OPERATIONS, redacted_input
from app.mcp_tools import MCP_NAMES, is_catalog_request
from app.personal_slack import Selection
from app.planfix import COMMENT_OPERATION
from app.youtrack_tools import (
    CLAIM_OPERATION,
    CLOSE_DUPLICATE_OPERATION,
    PROJECT_WRITE_OPERATIONS,
    SETTLE_OPERATION,
    STOP_OPERATION,
    WORK_OPERATIONS,
)
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed

from .connection_policy import ConnectionPolicy
from .connections import (
    PINNED_CONNECTOR_OPERATIONS,
    GraphConnectorCall,
    agent_connector_operation,
    explicit_connector_selection,
    scoped_operation_name,
)
from .connector_effects import OPERATIONS, ConnectorBinding, ConnectorEffect, ConnectorEvidence
from .contracts import Grant, RunScope, native_receipt_payload
from .input_identity import input_identity
from .target_claims import TargetClaimBusy
from .telemetry import SafeTracer, database_phase, tracer

if TYPE_CHECKING:
    from .product_connections import ProductConnections
    from .remediation_admission import RemediationPublication, SonarRead


_HOST_READ_REFUSALS = {
    "gitlab_merge_request": "invalid_repair_branch",
    "sonarqube_project_status": "source_changed",
    "youtrack_article_read": "article_lines_unavailable",
}
_HOST_WRITE_REFUSALS = {
    ("youtrack", CLAIM_OPERATION, "claim_refused"): "refused",
    ("gitlab", "gitlab_create_commit", "stale_before_image"): "stale_before_image",
}

# VictoriaLogs keeps only the transport-safe code and, when the provider
# answered, its numeric status. Response bodies, provider messages and
# credentials never enter the deterministic receipt.
_VICTORIALOGS_READ_FAILURES = frozenset({
    "provider_http_error", "response_unavailable", "connection_unavailable",
    "outcome_unknown", "output_limit",
})


class HostRefusal(ToolFailed):
    """A safe host failure reason without any provider message or payload."""

    def __init__(self, reason: str, *, status_code: int | None = None):
        super().__init__("Operation failed.")
        self.reason = reason
        self.status_code = status_code


@dataclass(frozen=True)
class HostInvocation:
    run_id: str
    call_id: str
    input_id: str
    tool_name: str
    arguments: dict[str, Any]
    # Set only by the server-side acceptance continuation. Ordinary graph hosts
    # leave these empty, so saved receipts and their identity are unchanged.
    input_turn_id: str = ""
    continuation_id: str = ""
    publication_source_sha: str | None = None
    acceptance_submission: Any = None


def recover_comment_result(evidence: ConnectorEvidence, arguments: dict[str, Any],
                           confirmed_issue: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Rebuild the one comment result from a proven dispatch, acknowledgement and exact readback."""
    from app.youtrack_tools import comment_result, scoped_comment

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


class _Invocation:
    def __init__(
        self, connectors: Any, authorize: Callable[[], Awaitable[None]] | None, *, recheck: bool,
        github_instance: str | None = None, effect: ConnectorEffect | None = None,
        owned_tracer: SafeTracer | None = None,
    ):
        self.connectors, self.authorize, self.recheck = connectors, authorize, recheck
        self.github_instance = github_instance
        self.loop = asyncio.get_running_loop()
        self.effect: ConnectorEffect | None = effect
        self.tracer = owned_tracer if owned_tracer is not None else tracer()

    async def check(self) -> None:
        authorize = self.authorize
        if authorize is not None:
            async def verify() -> None:
                await authorize()

            # Native SQL resources stay on their owning loop, even while the
            # canonical helper runs synchronous Store operations in a thread.
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(verify(), self.loop))

    def guarded(self, request: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def invoke(*args: Any, **kwargs: Any) -> Any:
            # A fenced credential rotation holds exclusive write ownership of the
            # exact instance and re-checks its generation and authority itself.
            # Its token exchange must not reborrow that Store transaction.
            fenced = fenced_transport()
            if not fenced:
                await self.check()
            method = args[0] if args else kwargs.get("method")
            if (self.effect is not None and self.effect.binding.operation not in MCP_NAMES
                    and method in {"POST", "PUT", "PATCH", "DELETE"}):
                path = args[1] if len(args) > 1 else kwargs["path"]
                payload, params = kwargs.get("json") or {}, kwargs.get("params")
                operation = self.effect.binding.operation
                if operation in INFRASTRUCTURE_WRITE_OPERATIONS:
                    # Retained dispatch keeps the exact target identity and hashes
                    # of the request, never bodies, keys or file contents.
                    payload = redacted_input(operation, self.effect.arguments)
                    params = None
                elif operation == "gitlab_api_write":
                    from app.gitlab import GitLab, redacted_evidence

                    token = GitLab.configuration(kwargs["credentials"]).token
                    payload = cast(dict[str, Any], redacted_evidence(payload, token))
                    params = cast(dict[str, Any] | None, redacted_evidence(params, token))
                await self.effect.claim(method, path, payload, params=params)
            with self.tracer.start_as_current_span("taskonaut.connector.request"):
                result = await request(*args, **kwargs)
            if not fenced and (self.recheck or method == "GET"):
                await self.check()
            return result
        return invoke

    def run[T](self, operation: Callable[[Any], Awaitable[T]]) -> T:
        bound = copy.copy(self.connectors)
        if self.github_instance is not None:
            bound.github = self.connectors.github.for_instance(self.github_instance)
        bound.locks = defaultdict(asyncio.Lock)
        bound.personal_slack = copy.copy(bound.personal_slack)
        bound.personal_slack.connectors, bound.personal_slack.locks = bound, {}
        for provider in ("github", *SCOPED_ADAPTERS):
            adapter = copy.copy(getattr(bound, provider))
            setattr(bound, provider, adapter)
            adapter.connectors = bound
            if self.effect is not None and provider == TOOLS[self.effect.binding.operation][0]:
                adapter.lifecycle = self.effect
            for key, value in vars(adapter).items():
                if isinstance(value, asyncio.Lock):
                    setattr(adapter, key, asyncio.Lock())
            if self.authorize is not None:
                adapter.request = self.guarded(adapter.request)
        if self.authorize is not None:
            bound.request = self.guarded(bound.request)

        async def execute() -> T:
            return await operation(bound)

        return asyncio.run(execute())


class CanonicalConnectorExecution:
    def __init__(self, connections: ProductConnections):
        self.connections = connections

    def _commit_from_reservation_rows(
        self, database, rows, reservation, grant: Grant, scope: RunScope, delivery,
    ) -> dict[str, Any]:
        """Return the one confirmed commit named by a permanent reservation."""
        import re

        from app.gitlab import CreateCommit
        from cryptography.fernet import InvalidToken

        from .connector_effects import load_evidence
        from .target_claims import inputs_digest

        matches = []
        for row in rows:
            evidence = load_evidence(database, row)
            if evidence.binding.operation != "gitlab_create_commit":
                continue
            try:
                original = json.loads(database.security.unseal(row.arguments))
                original_request = CreateCommit.model_validate(original)
                digest = inputs_digest("gitlab_create_commit", original, grant_id=grant.id)
                reserved = json.loads(reservation.digests)
            except (InvalidToken, ValueError, TypeError):
                raise PermissionError("The delivery commit reservation is invalid.") from None
            if reserved != [{"effect": "write", "digest": digest}]:
                continue
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            if (evidence.binding.grant_id != grant.id or evidence.binding.scope.turn_id != scope.turn_id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.grants_key != scope.grants_key
                    or evidence.phase != "dispatch_claimed" or dispatch is None or ack is None
                    or not any(item.outcome == "confirmed" for item in evidence.observations)):
                continue
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            desired = dispatch.desired
            if (not isinstance(observed, dict) or observed != ack
                    or row.fingerprint != hashlib.sha256(
                        f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
                    ).hexdigest()
                    or original_request.project_id != delivery.project_id
                    or original_request.start_sha != desired.get("start_sha")
                    or dispatch.method != "POST"
                    or dispatch.path != f"/projects/{delivery.project_id}/repository/commits"
                    or dispatch.payload.get("branch") != desired.get("branch")
                    or dispatch.payload.get("start_sha") != desired.get("start_sha")
                    or dispatch.payload.get("commit_message") != original_request.commit_message
                    or dispatch.payload.get("actions") != [
                        action.model_dump(exclude_none=True) for action in original_request.actions
                    ]
                    or dispatch.payload.get("force") is not False
                    or desired.get("project_id") != delivery.project_id
                    or ack.get("project_id") != delivery.project_id
                    or ack.get("branch") != desired.get("branch")
                    or ack.get("start_sha") != desired.get("start_sha")
                    or not isinstance(ack.get("branch"), str) or not ack["branch"].startswith("taskonaut/")
                    or not isinstance(ack.get("id"), str)
                    or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ack["id"]) is None):
                continue
            matches.append(ack)
        if len(matches) != 1:
            raise PermissionError("The delivery reservation has no unique confirmed commit.")
        return matches[0]

    async def terminal_delivery_fence(
        self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
    ) -> tuple[tuple[str, str, str, str] | None, dict[str, Any] | None]:
        """Check a typed delivery mutation and derive its permanent reservation."""
        from app.gitlab import Create, CreateCommit
        from cryptography.fernet import InvalidToken
        from pydantic import MISSING
        from sqlalchemy import func, select

        from .acceptance_contracts import DeliveryAcceptancePolicy, StructuredReviewPolicy
        from .agent_graph_artifacts import approved_gate_version
        from .agent_graph_contracts import EvidenceGateNode
        from .agent_graph_delivery_plan import approved_delivery_plan, approved_delivery_text
        from .agent_graph_rework import final_gate_visit
        from .goal_models import Goal
        from .models import Effect, Event, Turn
        from .target_claim_models import TargetClaim
        from .target_claims import inputs_digest

        reads = {
            "gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree",
            "gitlab_repository_commits", "gitlab_repository_file",
            "gitlab_pipelines", "gitlab_pipeline_jobs", "gitlab_job_logs",
        }
        if name not in reads | {"gitlab_create_commit", "gitlab_create_merge_request"}:
            raise PermissionError("Terminal delivery permits only its selected project operations.")
        try:
            schema = CreateCommit if name == "gitlab_create_commit" else Create if name == "gitlab_create_merge_request" else TOOLS[name][2]
            request = schema.model_validate(args)
        except ValueError:
            raise PermissionError("The terminal delivery request is not a valid typed mutation.") from None
        database = self.connections.database
        async with database.sessions.begin() as db:
            goal = await db.get(Goal, scope.session_id)
            child = await db.get(Turn, scope.turn_id)
            if (
                goal is None or child is None or child.session_id != scope.session_id
                or child.actor_id != scope.actor_id or goal.owner_id != scope.actor_id or goal.status != "active"
                or scope.goal_generation != goal.generation or scope.goal_contract != database.goals.contract(goal)
            ):
                raise PermissionError("The terminal delivery child is not the admitted goal.")
            child_event = await db.scalar(select(Event).where(
                Event.identity == f"graph-terminal-delivery-child:{child.id}",
            ))
            if (child_event is None or child_event.kind != "graph_terminal_delivery_child"
                    or (child_event.session_id, child_event.turn_id) != (child.session_id, child.id)):
                raise PermissionError("The terminal delivery child identity is unavailable.")
            try:
                child_identity = json.loads(database.security.unseal(child_event.content))
                root_id = child_identity["root_turn_id"]
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise PermissionError("The terminal delivery child identity is invalid.") from None
            if (not isinstance(root_id, str)
                    or goal.source_turn_id not in {child.id, root_id}
                    or child_identity != {"root_turn_id": root_id, "child_session_id": child.session_id,
                                          "child_turn_id": child.id}):
                raise PermissionError("The terminal delivery child identity changed.")
            event = await db.scalar(select(Event).where(Event.identity == f"graph-terminal-delivery:{root_id}"))
            if event is None or event.kind != "graph_terminal_delivery" or event.turn_id != root_id:
                raise PermissionError("The terminal delivery receipt is unavailable.")
            try:
                receipt = json.loads(database.security.unseal(event.content))
                proof = receipt["proof"]
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise PermissionError("The terminal delivery receipt is invalid.") from None
            admission, definition, pin = await database.graphs.lock_terminal_delivery_pin(db, root_id)
            root = await db.get(Turn, root_id)
            if (not isinstance(proof, dict) or root is None or event.session_id != root.session_id
                    or receipt.get("child_turn_id") != child.id or receipt.get("child_session_id") != child.session_id
                    or proof.get("root_turn_id") != root.id or root.actor_id != scope.actor_id):
                raise PermissionError("The terminal delivery receipt belongs to another child.")
            gate = next((node for node in definition.nodes if node.id == proof.get("gate_id")), None)
            if not isinstance(gate, EvidenceGateNode) or gate.delivery is None:
                raise PermissionError("The approved terminal delivery is unavailable.")
            delivery = gate.delivery
            visit = await final_gate_visit(db, database, definition, root.id, gate.id)
            if visit is None:
                raise PermissionError("The approved terminal gate has no current visit.")
            parent_scope = RunScope(root.session_id, root.id, root.actor_id, root.model,
                                    graph=database.graphs.pin(admission, gate, visit.ordinal))
            subject = await approved_gate_version(db, database, parent_scope, definition, gate)
            plan = None
            if definition.executor is not None:
                statement = subject.criteria.get("graph_outputs", {}).get("statement")
                if statement is None:
                    raise PermissionError("The approved delivery statement is unavailable.")
                plan = approved_delivery_plan(
                    subject.values.get(delivery.artifact_id), delivery.project_id, delivery.target_ref,
                    statement=statement,
                )
                delivery = delivery.model_copy(update={"project_id": plan.project_id, "target_ref": plan.target_branch})
            else:
                approved_delivery_text(subject.values.get(delivery.artifact_id))
                if delivery.project_id is None or delivery.target_ref is None:
                    raise PermissionError("A static delivery requires an explicit target.")
            choice = next((item for item in pin["choices"] if item.get("gate_id") == gate.id), None)
            policy = scope.goal_contract.terms.acceptance_policy if scope.goal_contract is not None else None
            if (
                choice is None or proof != {
                    "root_turn_id": root.id, "gate_id": gate.id, "version": subject.digest,
                    "artifact_id": delivery.artifact_id,
                    "artifact_digest": subject.artifact_digests.get(delivery.artifact_id),
                }
                or grant.id != delivery.grant_id or grant.revision != choice["grant_revision"]
                or grant.kind != "gitlab" or grant.read_only or request.project_id != delivery.project_id
                or not isinstance(policy, DeliveryAcceptancePolicy)
                or (policy.grant_id, policy.project_id, policy.target_branch) != (
                    delivery.grant_id, delivery.project_id, delivery.target_ref,
                )
                or policy.external_decision != delivery.external_decision or policy.pinned_candidate is not MISSING
                or policy.stand is not None or not isinstance(policy.structured_review, StructuredReviewPolicy)
            ):
                raise PermissionError("The delivery request does not match the retained approval and grant.")
            if name in reads:
                return None, None
            token = hashlib.sha256(f"{root.id}:{child.id}".encode()).hexdigest()
            commit_prefix = f"grant:terminal-delivery:{token}:commit:"
            base_prefix = commit_prefix + "base:"
            repair_prefix = commit_prefix + "repair:"
            if isinstance(request, CreateCommit):
                if plan is not None and plan.single_commit_paths is not None:
                    if request.branch is not None:
                        raise PermissionError("The approved plan permits only one commit.")
                    if {action.file_path for action in request.actions} != set(plan.single_commit_paths):
                        raise PermissionError("The single commit must contain exactly the approved files.")
                base_target = base_prefix + request.start_sha
                base_exists = await db.scalar(select(TargetClaim.target).where(
                    TargetClaim.target.startswith(base_prefix),
                ).limit(1))
                if base_exists is None:
                    if request.branch is not None:
                        raise PermissionError("The first delivery commit must create an isolated branch.")
                    if plan is not None and request.start_sha != plan.base_sha:
                        raise PermissionError("The first delivery commit must start at the approved plan SHA.")
                    commit_target = base_target
                else:
                    if request.branch is None:
                        if base_target != base_exists:
                            raise PermissionError("A delivery repair must use the confirmed delivery branch.")
                        commit_target = base_target
                    else:
                        commit_target = repair_prefix + request.start_sha
                target = commit_target
            else:
                commit_target = await db.scalar(select(TargetClaim.target).where(
                    TargetClaim.target.startswith(base_prefix),
                ).limit(1))
                if commit_target is None:
                    raise PermissionError("The delivery merge request has no base commit reservation.")
                target = f"grant:terminal-delivery:{token}:mr"
            effect = "write" if name == "gitlab_create_commit" else "publish"
            fence = (target, effect, name, inputs_digest(name, args, grant_id=grant.id))
            if isinstance(request, CreateCommit):
                if any(action.action == "delete" for action in request.actions):
                    raise PermissionError("Terminal delivery does not authorize file deletion.")
                if request.branch is not None:
                    base_target = await db.scalar(select(TargetClaim.target).where(
                        TargetClaim.target.startswith(base_prefix),
                    ).limit(1))
                    reservation = await db.get(TargetClaim, base_target) if base_target is not None else None
                    if (reservation is None or reservation.state != "remediation_held"
                            or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                            != (scope.actor_id, scope.session_id, scope.turn_id)
                            or reservation.intent != "gitlab_create_commit"
                            or reservation.policy_generation != (scope.goal_generation or 0)
                            or reservation.policy_key != scope.grants_key):
                        raise PermissionError("The repair commit has no base delivery reservation.")
                    rows = list(await db.scalars(select(Effect).where(
                        Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                        Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                    )))
                    base_commit = self._commit_from_reservation_rows(
                        database, rows, reservation, grant, scope, delivery,
                    )
                    if request.branch != base_commit["branch"]:
                        raise PermissionError("The repair commit targets another delivery branch.")
                    confirmed = await self._confirmed_delivery_commits(scope, grant, rows=rows)
                    chain = self._delivery_commit_chain(confirmed, base_commit)
                    if chain is None or request.start_sha != chain[-1]["id"]:
                        raise PermissionError("The repair commit must start at the last confirmed delivery head.")
                    attempts = await db.scalar(select(func.count()).select_from(TargetClaim).where(
                        TargetClaim.target.startswith(repair_prefix),
                    ))
                    if (attempts or 0) >= 2 and await db.get(TargetClaim, commit_target) is None:
                        raise PermissionError("The delivery exhausted its two CI repair attempts.")
                return fence, None
            reservation = await db.get(TargetClaim, commit_target)
            if (reservation is None or reservation.state != "remediation_held"
                    or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                    != (scope.actor_id, scope.session_id, scope.turn_id)
                    or reservation.intent != "gitlab_create_commit"
                    or reservation.policy_generation != (scope.goal_generation or 0)
                    or reservation.policy_key != scope.grants_key):
                raise PermissionError("The delivery commit has no permanent dispatch reservation.")
            rows = list(await db.scalars(select(Effect).where(
                Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
            )))
            commit = self._commit_from_reservation_rows(
                database, rows, reservation, grant, scope, delivery,
            )
            if (not isinstance(request, Create) or request.source_branch != commit["branch"]
                    or request.target_branch != delivery.target_ref):
                raise PermissionError("The merge request does not match the confirmed delivery commit.")
            return fence, commit

    async def _confirmed_delivery_commits(
        self, scope: RunScope, grant: Grant, *, rows: list | None = None,
    ) -> list[dict[str, Any]]:
        """Validate every confirmed commit in this delivery child's linear loop."""
        import re

        from app.gitlab import CreateCommit
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from .acceptance_contracts import DeliveryAcceptancePolicy
        from .connector_effects import load_evidence
        from .models import Effect

        policy = scope.goal_contract.terms.acceptance_policy if scope.goal_contract is not None else None
        if not isinstance(policy, DeliveryAcceptancePolicy):
            raise PermissionError("The delivery commit has no accepted policy.")
        database = self.connections.database
        if rows is None:
            async with database.sessions() as db:
                rows = list(await db.scalars(select(Effect).where(
                    Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                    Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                )))
        commits = []
        for row in rows:
            evidence = load_evidence(database, row)
            if evidence.binding.operation != "gitlab_create_commit":
                continue
            if (evidence.binding.grant_id != grant.id
                    or evidence.binding.scope.session_id != scope.session_id
                    or evidence.binding.scope.turn_id != scope.turn_id
                    or evidence.binding.scope.actor_id != scope.actor_id
                    or evidence.binding.scope.grants_key != scope.grants_key):
                continue
            try:
                original = json.loads(database.security.unseal(row.arguments))
                request = CreateCommit.model_validate(original)
            except (InvalidToken, ValueError, TypeError):
                raise PermissionError("The delivery commit evidence is invalid.") from None
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            desired = dispatch.desired if dispatch is not None else None
            if (
                evidence.phase != "dispatch_claimed" or dispatch is None or ack is None
                or not isinstance(observed, dict) or observed != ack
                or not any(item.outcome == "confirmed" for item in evidence.observations)
                or row.fingerprint != hashlib.sha256(
                    f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                or not isinstance(desired, dict)
                or request.project_id != policy.project_id
                or request.start_sha != desired.get("start_sha")
                or dispatch.method != "POST"
                or dispatch.path != f"/projects/{policy.project_id}/repository/commits"
                or dispatch.payload.get("branch") != desired.get("branch")
                # A branch-bound repair omits start_sha from the payload; the
                # connector preflight-checked the branch head and the
                # acknowledgement records that parent as start_sha.
                or dispatch.payload.get("start_sha", desired.get("start_sha")) != desired.get("start_sha")
                or dispatch.payload.get("commit_message") != request.commit_message
                or dispatch.payload.get("actions") != [
                    action.model_dump(exclude_none=True) for action in request.actions
                ]
                or dispatch.payload.get("force") is not False
                or desired.get("project_id") != policy.project_id
                or ack.get("project_id") != policy.project_id
                or ack.get("branch") != desired.get("branch")
                or ack.get("start_sha") != desired.get("start_sha")
                or not isinstance(ack.get("branch"), str) or not ack["branch"].startswith("taskonaut/")
                or not isinstance(ack.get("id"), str)
                or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ack["id"]) is None
            ):
                continue
            commits.append(ack)
        return commits

    @staticmethod
    def _delivery_commit_chain(
        commits: list[dict[str, Any]], base: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        """Return the one linear chain rooted at the base commit, or None."""
        by_id = {commit["id"]: commit for commit in commits}
        if len(by_id) != len(commits) or base.get("id") not in by_id:
            return None
        if any(commit.get("branch") != base.get("branch") for commit in commits):
            return None
        children: dict[str, list[dict[str, Any]]] = {}
        roots = []
        for commit in commits:
            parent = commit.get("start_sha")
            if parent in by_id:
                children.setdefault(parent, []).append(commit)
            else:
                roots.append(commit)
        if len(roots) != 1 or roots[0].get("id") != base.get("id"):
            return None
        chain = [base]
        seen = {base["id"]}
        while True:
            following = children.get(chain[-1]["id"], [])
            if not following:
                break
            if len(following) != 1 or following[0]["id"] in seen:
                return None
            chain.append(following[0])
            seen.add(following[0]["id"])
        return chain if len(chain) == len(commits) else None

    async def terminal_delivery_candidate(
        self, scope: RunScope, grant: Grant, iid: int, sha: str,
    ) -> dict[str, Any]:
        """Resolve only this child's confirmed, permanently reserved new MR."""
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from .connector_effects import load_evidence
        from .models import Effect
        from .target_claim_models import TargetClaim

        database = self.connections.database
        async with database.sessions() as db:
            rows = list(await db.scalars(select(Effect).where(
                Effect.session_id == scope.session_id, Effect.turn_id == scope.turn_id,
                Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
            )))
            candidates = []
            for row in rows:
                evidence = load_evidence(database, row)
                if evidence.binding.operation != "gitlab_create_merge_request":
                    continue
                try:
                    args = json.loads(database.security.unseal(row.arguments))
                except (InvalidToken, ValueError):
                    raise PermissionError("The delivery MR effect is invalid.") from None
                candidates.append((row.id, row.fingerprint, row.tool_name, args, evidence))
        commits = await self._confirmed_delivery_commits(scope, grant)
        commit_ids = {commit["id"] for commit in commits}
        matches = []
        for effect_id, fingerprint, tool_name, args, evidence in candidates:
            fence, commit = await self.terminal_delivery_fence(scope, grant, "gitlab_create_merge_request", args)
            async with database.sessions() as db:
                reservation = await db.get(TargetClaim, fence[0])
                if (reservation is None or reservation.state != "remediation_held"
                        or (reservation.actor_id, reservation.session_id, reservation.turn_id)
                        != (scope.actor_id, scope.session_id, scope.turn_id)
                        or reservation.intent != fence[2]
                        or reservation.policy_generation != (scope.goal_generation or 0)
                        or reservation.policy_key != scope.grants_key):
                    continue
                try:
                    if json.loads(reservation.digests) != [{"effect": fence[1], "digest": fence[3]}]:
                        continue
                except ValueError:
                    continue
            dispatch, ack = evidence.dispatch, evidence.acknowledgement
            observed = evidence.readbacks[-1] if evidence.readbacks else None
            if (
                commit is None or evidence.binding.grant_id != grant.id
                or evidence.binding.scope.session_id != scope.session_id
                or evidence.binding.scope.turn_id != scope.turn_id
                or evidence.binding.scope.actor_id != scope.actor_id
                or evidence.phase != "dispatch_claimed" or dispatch is None or not isinstance(ack, dict)
                or not isinstance(observed, dict) or not any(item.outcome == "confirmed" for item in evidence.observations)
                or fingerprint != hashlib.sha256(
                    f"{tool_name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                or dispatch.method != "POST" or dispatch.path != f"/projects/{args['project_id']}/merge_requests"
                or dispatch.desired.get("source_sha") not in commit_ids
                or dispatch.payload.get("source_branch") != commit["branch"]
                or dispatch.payload.get("target_branch") != args["target_branch"]
                or ack.get("iid") != iid or type(ack.get("id")) is not int
                or ack.get("project_id") != int(args["project_id"])
                or observed.get("iid") != iid or observed.get("id") != ack.get("id")
                or observed.get("project_id") != ack.get("project_id")
                or observed.get("source_branch") != commit["branch"]
                or observed.get("target_branch") != args["target_branch"]
                    or observed.get("source_sha") != dispatch.desired.get("source_sha")
            ):
                continue
            chain = self._delivery_commit_chain(commits, commit)
            if chain is None or chain[-1].get("id") != sha:
                continue
            matches.append({
                "effect_id": effect_id, "project_id": args["project_id"], "iid": iid,
                "mr_id": ack["id"], "source_branch": commit["branch"],
                "target_branch": args["target_branch"], "sha": sha, "base_sha": commit["start_sha"],
            })
        if len(matches) != 1:
            raise PermissionError("The candidate is not this delivery's confirmed new merge request and head.")
        return matches[0]

    def _context_read(self, scope: RunScope, grant: Grant, operation: str,
                      arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate each collection constituent without widening its outer grant."""
        from app.capabilities import descriptor_for
        from pydantic_ai.tools import ToolDefinition

        from .connections import canonical_connection_operation

        descriptor = descriptor_for(operation)
        if (descriptor is None or descriptor.provider != grant.kind or descriptor.effect != "read"
                or descriptor.remote_inference):
            raise ToolFailed("Context collection requires a confirmed mechanical read operation.")
        full_name = f"{grant.kind}_{grant.id[:8]}_" + operation.removeprefix(grant.kind + "_")
        canonical_connection_operation(scope, full_name, ToolDefinition(name=full_name, metadata={
            "taskonaut_connection": {"operation": operation, "grant_id": grant.id},
        }))
        policy = ConnectionPolicy.model_validate(grant.policy)
        if not policy.allows(operation) or policy.needs_approval(descriptor.approval):
            raise PermissionError("A context constituent is not permitted by the selected account policy.")
        return descriptor.schema.model_validate(arguments).model_dump(mode="json", exclude_unset=True)

    def _host_request(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any],
                      host: HostInvocation) -> tuple[str, dict[str, Any]]:
        from app.capabilities import descriptor_for
        from pydantic_ai.tools import ToolDefinition

        from .connections import canonical_connection_operation

        full_name = scoped_operation_name(grant.kind, grant.id, name)
        graph_ok = scope.graph is not None and (
            host.call_id == f"visit_{scope.graph.visit}"
            or host.call_id.startswith(f"wait_{scope.graph.visit}_")
        )
        continuation_ok = (
            scope.graph is None and bool(scope.acceptance_continuation_id)
            and host.continuation_id == scope.acceptance_continuation_id
            and bool(host.input_turn_id)
            and host.call_id.startswith("acceptance_merge")
        )
        if (not isinstance(host, HostInvocation)
                or not all(isinstance(value, str) and value for value in (host.run_id, host.call_id, host.input_id))
                or host.run_id != scope.root_run_id or not (graph_ok or continuation_ok)
                or host.tool_name != full_name or host.arguments != arguments):
            raise ToolFailed("The host invocation does not match the original tool request.")
        descriptor = descriptor_for(name)
        if descriptor is None or name not in TOOLS:
            raise ToolFailed("The connected operation is unavailable.")
        if descriptor.write and name not in OPERATIONS:
            raise ToolFailed("This connector write has no canonical dispatch fence.")
        canonical_connection_operation(scope, full_name, ToolDefinition(name=full_name, metadata={
            "taskonaut_connection": {"operation": name, "grant_id": grant.id},
        }))
        policy = ConnectionPolicy.model_validate(grant.policy)
        if not policy.allows(name):
            raise PermissionError("The selected account policy does not permit this operation.")
        if policy.needs_approval(descriptor.approval) and not continuation_ok:
            raise PermissionError("This operation requires an approved agent tool invocation.")
        from pydantic import ValidationError

        try:
            validated = descriptor.schema.model_validate(arguments)
        except ValidationError:
            raise HostRefusal("invalid_arguments") from None
        return full_name, validated.model_dump(exclude_unset=True)

    async def _remediation_publication(
        self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
        host_invocation: HostInvocation,
    ) -> RemediationPublication:
        """Derive one commit or merge request only from the saved admitted finding."""
        from app.remediation import PUBLICATION_OPERATIONS

        from .remediation_admission import validate_saved_remediation_publication

        if name not in PUBLICATION_OPERATIONS:
            raise PermissionError("This operation is not a remediation publication.")
        if (scope.graph is None or grant.read_only
                or host_invocation.call_id != f"visit_{scope.graph.visit}"):
            raise PermissionError("This remediation publication requires the deterministic write grant.")
        product = grant.policy.get("product") if isinstance(grant.policy, dict) else None
        base_url = product.get("base_url") if isinstance(product, dict) else None
        if not isinstance(base_url, str) or not base_url:
            raise PermissionError("The remediation publication has no confirmed GitLab destination.")
        async with self.connections.database.sessions() as db:
            node = await self.connections.database.graphs.authorize(db, scope)
            _, definition, _ = await self.connections.database.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            outputs = await self.connections.database.graphs.previous_outputs(
                db, scope.graph, definition,
            )
        try:
            return validate_saved_remediation_publication(node, definition, outputs, args, base_url)
        except (TypeError, ValueError) as error:
            raise PermissionError(str(error)) from None

    async def _review_job_admission(self, scope: RunScope, grant: Grant, host_invocation: HostInvocation):
        """Resolve review job authority from the authorized deterministic visit."""
        from .review_job_admission import validate_saved_review_job

        if (scope.graph is None or grant.kind != "gitlab" or grant.read_only
                or host_invocation.call_id != f"visit_{scope.graph.visit}"):
            raise PermissionError("A review job requires an authorized deterministic GitLab write visit.")
        async with self.connections.database.sessions() as db:
            node = await self.connections.database.graphs.authorize(db, scope)
            _, definition, _ = await self.connections.database.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            outputs = await self.connections.database.graphs.previous_outputs(db, scope.graph, definition)
        if getattr(node, "grant_id", None) != grant.id:
            raise PermissionError("The review job visit does not use this grant.")
        try:
            return validate_saved_review_job(node, definition, outputs)
        except (TypeError, ValueError) as error:
            raise PermissionError(str(error)) from None

    async def _planfix_comment_admission(
        self, scope: RunScope, grant: Grant, args: dict[str, Any], host: HostInvocation,
    ) -> str:
        from .agent_graph_contracts import DeterministicNode
        from .planfix_comment_admission import planfix_comment_source, planfix_comment_target

        if scope.graph is None or host.call_id != f"visit_{scope.graph.visit}":
            raise PermissionError("A Planfix comment requires a saved deterministic visit.")
        policy = ConnectionPolicy.model_validate(grant.policy)
        reads = ("planfix_task_read", "planfix_task_comments")
        if not all(policy.allows(operation) for operation in reads):
            raise PermissionError("The Planfix comment connection must allow task and comment readback.")
        graphs = self.connections.database.graphs
        async with self.connections.database.sessions() as db:
            node = await graphs.authorize(db, scope)
            if not isinstance(node, DeterministicNode) or node.grant_id != grant.id:
                raise PermissionError("The Planfix comment visit does not use this grant.")
            _, definition, _ = await graphs.definition_for(db, scope.turn_id, invocation_id=scope.graph.invocation_id)
            try:
                source = planfix_comment_source(definition, node)
                outputs = await graphs.previous_outputs(db, scope.graph, definition)
                resolved = graphs.resolve_inputs(node, outputs, "", definition)
            except ValueError as error:
                raise PermissionError(str(error)) from None
        readers = [item for item in scope.grants if item.id == source.grant_id]
        if len(readers) != 1 or type(resolved.get("task_id")) is not int or resolved != args:
            raise PermissionError("The comment differs from the saved Planfix task read or publication intent.")
        return planfix_comment_target(grant, readers[0], args)

    @staticmethod
    def _remediation_sonar_grant(scope: RunScope, read: SonarRead) -> Grant:
        selected = next((grant for grant in scope.grants if grant.id == read.grant_id), None)
        if selected is None or selected.kind != "sonarqube" or not selected.read_only:
            raise PermissionError("SonarQube remediation requires its separate read-only grant.")
        return selected

    async def _recheck_remediation_sonar(
        self, scope: RunScope, read: SonarRead, authorize: Callable[[], Awaitable[None]],
    ) -> str:
        from app.remediation import SONAR_READ_OPERATION

        grant = self._remediation_sonar_grant(scope, read)
        args = self._context_read(scope, grant, SONAR_READ_OPERATION, read.arguments.model_dump(mode="json"))
        service = self.connections
        if scope.goal_contract is not None:
            await service.database.authorize_goal_tool(
                scope, SONAR_READ_OPERATION, args, grant_id=grant.id, claim=False,
            )
        credentials = await service.credentials(scope, grant)

        async def observe(bound: Any) -> Any:
            config = bound.sonarqube.configuration(credentials)
            return await bound.sonarqube.project_findings(args, config)

        try:
            result = await self.call(observe, authorize=authorize, recheck=True)
            read.confirm(result)
        except (ConnectorError, ValueError) as error:
            raise ToolFailed(str(error)) from None
        # The canonical adapter builds the link from the authorized endpoint and
        # the pinned issue key; provider messages never become MR text.
        return result["findings"][0]["link"]

    async def _blocked_goal_binding(
        self, db: Any, scope: RunScope, root: Any, actor: Any,
    ) -> Any:
        """Verify the strictly bound, owner-authored blocked goal for this root."""
        from .goal_models import Goal, GoalTurn

        database = self.connections.database
        goal = await db.get(Goal, scope.session_id)
        binding = await db.get(GoalTurn, root.id)
        if (root.session_id != scope.session_id or root.actor_id != actor.id
                or goal is None or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
                or goal.source_turn_id != root.id or goal.status != "blocked"
                or binding is None or binding.session_id != scope.session_id
                or binding.generation != goal.generation or binding.generated is not False
                or database.goals.contract(goal) is None):
            raise PermissionError("The original goal is not a blocked owner-authored root.")
        return goal

    async def _blocked_root_claim(
        self, db: Any, scope: RunScope, root: Any, actor: Any, current_effect_id: str | None,
    ) -> None:
        """Require verified blocked provenance for this exact original goal."""
        from sqlalchemy import select

        from .acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
        from .acceptance_service import identity
        from .models import Effect, Session, Turn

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
            from .delegation_models import DelegatedSession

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

    @staticmethod
    def _release_sessions(scope: RunScope) -> Any:
        """Select the original private session and every descendant session."""
        from sqlalchemy import select

        from .delegation_models import DelegatedSession
        from .models import Session

        descendants = select(DelegatedSession.session_id).where(
            DelegatedSession.parent_session_id == scope.session_id,
        ).cte(recursive=True)
        descendants = descendants.union(select(DelegatedSession.session_id).join(
            descendants, DelegatedSession.parent_session_id == descendants.c.session_id,
        ))
        return select(descendants.c.session_id).union(select(Session.id).where(
            Session.id == scope.session_id,
        ))

    async def _require_no_competing_work(
        self, db: Any, scope: RunScope, root: Any, current_effect_id: str | None,
    ) -> None:
        """Reject submission history, unresolved effects and competing descendants."""
        from sqlalchemy import select

        from .acceptance_models import AcceptanceSubmission
        from .agent_graph_models import AgentGraphInvocation
        from .delegation_models import DelegatedSession
        from .models import Effect, Turn

        sessions = self._release_sessions(scope)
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
        from .agent_graph_contracts import AgentNode
        from .agent_graph_models import AgentGraphAdmission, AgentGraphRun
        from .agent_graph_result import read_result_receipt
        from .agent_graph_service import _admitted_manifest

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

    async def _failed_not_dispatched_claim(
        self, db: Any, scope: RunScope, root: Any, actor: Any,
        claim: Any, current_effect_id: str | None,
    ) -> None:
        """Free a claim only for a blocked failed root with one withheld commit."""
        from app.capabilities import descriptor_for
        from cryptography.fernet import InvalidToken
        from sqlalchemy import select

        from .agent_graph_contracts import DeterministicNode
        from .agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
        from .agent_graph_result import read_result_receipt
        from .agent_graph_service import _admitted_manifest
        from .connector_effects import load_evidence
        from .models import Effect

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
        operation = "gitlab_create_commit"
        if not isinstance(node, DeterministicNode) or node.operation != operation:
            raise PermissionError("The failed root graph is not blocked at the withheld commit.")
        visit = await db.get(AgentGraphVisit, (root.id, run.visit))
        if (visit is None or visit.node_id != run.node_id or visit.invocation_id is not None
                or visit.output is not None or visit.output_digest is not None
                or visit.conversation_ref is not None):
            raise PermissionError("The failed root commit visit is not pending.")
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
            Effect.session_id.in_(self._release_sessions(scope)),
        ).order_by(Effect.created_at, Effect.id)))
        after = [
            row for row in effects
            if row.id != current_effect_id and (row.created_at, row.id) > claim_key
        ]
        if len(after) != 1:
            raise PermissionError("The failed root has no sole post-claim withheld commit.")
        row = after[0]
        if (row.session_id != scope.session_id or row.turn_id != root.id
                or row.actor_id != actor.id or row.state != "not_dispatched"):
            raise PermissionError("The withheld commit receipt is not a proven non-dispatch.")
        try:
            raw_arguments = database.security.unseal(row.arguments)
            if isinstance(raw_arguments, bytes):
                raw_arguments = raw_arguments.decode()
            if not isinstance(raw_arguments, str) or row.fingerprint != hashlib.sha256(
                f"{row.tool_name}:{raw_arguments}".encode()
            ).hexdigest():
                raise ValueError
        except (InvalidToken, ValueError, UnicodeDecodeError):
            raise PermissionError("The withheld commit receipt identity is invalid.") from None
        try:
            evidence = load_evidence(database, row)
        except ToolFailed:
            raise PermissionError("The withheld commit receipt is unavailable.") from None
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
                or evidence.phase != "reserved" or evidence.dispatch is not None
                or evidence.acknowledgement is not None or evidence.host_result is not None
                or evidence.readbacks != [None] or evidence.progress or evidence.manual
                or len(evidence.observations) != 1
                or evidence.observations[0].outcome != "not_dispatched"
                or evidence.observations[0].basis != "stale_before_image"):
            raise PermissionError("The withheld commit receipt is not the proven pre-dispatch refusal.")

    async def _confirmed_tracker_issue(self, scope: RunScope, grant: Grant,
                                       args: dict[str, Any], *, action: str,
                                       current_effect_id: str | None = None) -> dict[str, Any]:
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

        from .connector_effects import load_evidence
        from .models import Effect, Session, Turn, User
        from .youtrack_claim import confirmed_claim

        decision = None
        if action == SETTLE_OPERATION:
            from .youtrack_delivery import delivery_decision

            decision = await delivery_decision(
                self.connections.database, scope, args["submission_id"],
                grant=grant, issue_id=issue_id, project=project, arguments=args,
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
        async with self.connections.database.sessions() as db:
            if action == STOP_OPERATION:
                # Never search backwards for a matching issue behind a newer claim.
                rows = (await db.scalars(receipts.order_by(Effect.settled_at.desc().nulls_first()).limit(2))).all()
                if not rows or not rows[0].settled_at or (
                    len(rows) == 2 and rows[0].settled_at == rows[1].settled_at
                ):
                    raise PermissionError("The session has no unambiguous latest claim.")
                rows = rows[:1]
                turn_id = rows[0].turn_id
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
                    if prior.status == "completed":
                        try:
                            await self._blocked_root_claim(db, scope, prior, recovery_actor, current_effect_id)
                        except PermissionError:
                            raise
                        except (ValueError, TypeError, OSError, KeyError, InvalidToken, ToolFailed) as error:
                            raise PermissionError("The blocked goal evidence is unavailable.") from error
                    elif prior.status == "failed":
                        try:
                            await self._failed_not_dispatched_claim(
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

    async def _workspace_commit_reader(self, scope: RunScope):
        """Read bounded text files from the exact prepared session workspace."""
        import base64

        from pydantic import TypeAdapter
        from pydantic_ai.workspaces import WorkspaceRef

        from .models import Session
        from .runner_contracts import RunnerScope
        from .runner_workspace import RunnerBackend

        database = self.connections.database
        async with database.sessions() as db:
            session = await db.get(Session, scope.session_id)
            if (session is None or session.workspace_scope != scope.workspace_key
                    or not session.workspace):
                raise PermissionError("The workspace commit has no prepared session workspace.")
            try:
                reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace)
            except ValueError:
                raise PermissionError("The workspace commit reference is invalid.") from None
        backend = RunnerBackend(
            database.settings,
            scope=RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key),
            ref=reference, database=database, session_id=scope.session_id,
        )
        script = (
            "import base64,os,stat,sys; p=os.path.realpath(sys.argv[1]); root='/workspace'; "
            "assert p.startswith(root+os.sep); "
            "fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); "
            "assert stat.S_ISREG(os.fstat(fd).st_mode); data=os.read(fd,500002); os.close(fd); "
            "sys.stdout.write(base64.b64encode(data).decode())"
        )

        async def read(path: str) -> bytes:
            result = await backend.run(
                ["python3", "-I", "-c", script, f"/workspace/{path}"], timeout=30,
            )
            if result.exit_code != 0:
                raise PermissionError("The workspace commit file is unavailable.")
            try:
                return base64.b64decode(result.stdout, validate=True)
            except ValueError:
                raise PermissionError("The workspace commit file result is invalid.") from None

        return read

    async def _authorize(self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
                         input_id: str, host: HostInvocation | None, effect: ConnectorEffect | None,
                         ctx: RunContext[RunScope] | None = None, *, claim: bool = True,
                         ) -> dict[str, Any] | None:
        service = self.connections
        # A delivery child may only use its approved project and typed operations.
        from app.capabilities import descriptor_for
        from sqlalchemy import func, select

        from .goal_models import Goal
        from .models import Event, Turn

        child_prefix = "graph-terminal-delivery-child:"
        request_prefix = "terminal-delivery:"
        direct = select(Event.id).where(Event.identity == child_prefix + scope.turn_id)
        inherited = (
            select(Turn.id).join(Goal, Goal.source_turn_id == Turn.id)
            .outerjoin(Event, Event.identity == child_prefix + Turn.id)
            .where(Goal.session_id == scope.session_id,
                   Event.id.is_not(None) | (func.substr(Turn.request_key, 1, len(request_prefix)) == request_prefix))
        )
        async with service.database.sessions() as db:
            delivery = await db.scalar(select(direct.exists() | inherited.exists()))
        descriptor = descriptor_for(name)
        if delivery and descriptor is not None and descriptor.effect == "read" and not descriptor.remote_inference:
            await self.terminal_delivery_fence(scope, grant, name, args)
        if delivery and (descriptor is None or descriptor.effect != "read" or descriptor.remote_inference):
            if name in {"gitlab_create_commit", "gitlab_create_merge_request"}:
                fence, commit = await self.terminal_delivery_fence(scope, grant, name, args)
                if effect is not None:
                    effect.once_fence = fence
                    effect.delivery_constraint = {
                        "project_id": args["project_id"],
                        "target_ref": scope.goal_contract.terms.acceptance_policy.target_branch,
                        "commit": commit,
                    }
                    if name == "gitlab_create_commit" and service.database.settings.delivery_checks:
                        effect.delivery_constraint["check_session_id"] = scope.session_id
            else:
                raise PermissionError("Terminal delivery permits only its typed commit and merge request.")
        confirmed_issue = None
        if name in MCP_NAMES and (host is not None or scope.graph is None or scope.authority_id is None):
            raise PermissionError("MCP requires an explicitly admitted agent-node connection.")
        normal_read = (
            descriptor is not None
            and descriptor.effect == "read"
            and not descriptor.remote_inference
            and effect is None
            and not delivery
            and name not in MCP_NAMES
            and name not in WORK_OPERATIONS
            and name not in CONTEXT_OPERATIONS
            and not scope.acceptance_continuation_id
            and not (host is not None and host.call_id.startswith("wait_"))
        )
        if normal_read:
            service.require_grant(scope, grant)
        else:
            await service.check(scope, grant)
        product = grant.policy.get("product") or {}
        shared_tracker = name in PROJECT_WRITE_OPERATIONS and product.get("account_scope") == "full"
        if (name in WORK_OPERATIONS or shared_tracker) and (
            host is None or scope.graph is None or grant.kind != "youtrack"
            or grant.id != service.database.settings.youtrack_claim_grant
        ):
            raise PermissionError("YouTrack lifecycle operations require a deterministic step and the enrolled grant.")
        if name in WORK_OPERATIONS or (
            name == "youtrack_issue_comment" and grant.kind == "youtrack" and product.get("account_scope") != "full"
        ):
            confirmed_issue = await self._confirmed_tracker_issue(
                scope, grant, args, action=name,
                **({"current_effect_id": effect.identity} if name == STOP_OPERATION and effect is not None else {}),
            )
        if effect is not None:
            await effect.check_requester()
        if not normal_read:
            await service.database.authorize_scope(scope, input_id=input_id)
        connector_read = None
        if scope.authority_id is not None:
            if scope.graph is None:
                raise PermissionError("Retained authority requires a graph binding.")
            from .connections import require_connector_reservation, require_reservations

            if host is not None:
                fingerprint = hashlib.sha256(json.dumps(
                    [name, grant.id, host.arguments], sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                ).encode()).hexdigest()
                identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}"
            if host is not None and host.call_id.startswith("wait_"):
                parts = host.call_id.split("_")
                if (len(parts) != 3 or parts[1] != str(scope.graph.visit)
                        or not parts[2].isascii() or not parts[2].isdigit() or int(parts[2]) < 1):
                    raise PermissionError("Invalid retained wait invocation identity.")
                identity = f"{scope.graph.run_id}:wait:{scope.graph.visit}:{parts[2]}"
            async with service.database.sessions() as db:
                definition = None
                if host is None:
                    from pydantic_ai.tools import ToolDefinition

                    full_name = scoped_operation_name(grant.kind, grant.id, name)
                    definition = ToolDefinition(name=full_name, metadata={"taskonaut_connection": {
                        "operation": name, "grant_id": grant.id,
                    }})
                call = GraphConnectorCall(grant, name, args, definition)
                if normal_read:
                    connector_read = call
                else:
                    await call.authorize(service.database.graphs, db, scope)
                if host is None:
                    if ctx is None:
                        raise PermissionError("The connector call has no native invocation context.")
                    await require_connector_reservation(db, scope, grant, name, args, input_id, ctx)
                else:
                    await require_reservations(db, scope, identity, fingerprint, None)
        if host is not None and scope.graph is None:
            if not scope.acceptance_continuation_id:
                raise PermissionError("A host invocation without a graph is not an admitted continuation.")
            await service.database.acceptance.authorize_merge_continuation(
                scope, grant, name, args, host.input_turn_id,
            )
        elif host is not None:
            from .agent_graph_contracts import DeterministicNode, PredicateWait, WaitNode

            if scope.graph is None:
                raise PermissionError("The graph host invocation requires its binding.")
            async with service.database.sessions() as db:
                if input_id != await service.database.goals.acceptance_input_frontier(db, scope.turn_id):
                    raise PermissionError("New guidance superseded this connector operation's input.")
                node = await service.database.graphs.authorize(db, scope)
                deterministic = (isinstance(node, DeterministicNode) and node.operation == name
                                 and node.grant_id == grant.id and host.call_id == f"visit_{scope.graph.visit}")
                if deterministic and name == CLOSE_DUPLICATE_OPERATION:
                    from .youtrack_duplicate import check_close_duplicate_dispatch

                    _admission, definition, _routes = await service.database.graphs.definition_for(
                        db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                    )
                    await check_close_duplicate_dispatch(
                        service.database, db, scope, definition, node, args,
                    )
                if shared_tracker:
                    from .agent_graph_contracts import InputBinding, LiteralBinding
                    from .agent_graph_instance import admitted_parameters

                    binding = node.inputs.get("project")
                    project = None
                    if isinstance(binding, LiteralBinding):
                        project = binding.value
                    elif isinstance(binding, InputBinding) and scope.graph.invocation_id is None:
                        project = (await admitted_parameters(service.database, db, scope.turn_id)).get(binding.key)
                    if not deterministic or not project or args.get("project") != project:
                        raise PermissionError("A shared YouTrack action requires a project pinned at admission.")
                wait = (isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait)
                        and node.wait.operation == name and node.wait.grant_id == grant.id)
                if wait:
                    from datetime import UTC, datetime

                    from app.capabilities import descriptor_for
                    from sqlalchemy import select

                    from .agent_graph_wait import GraphWaits
                    from .models import Event, User

                    descriptor = descriptor_for(name)
                    row = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(scope.graph)))
                    actor = await db.get(User, scope.actor_id, populate_existing=True)
                    try:
                        state = json.loads(service.database.security.unseal(row.content)) if row and row.kind == "graph_wait" else {}
                        pending, pins, progress = state["pending"], state["binding"], state["progress"]
                        wait = (descriptor is not None and descriptor.effect == "read" and not descriptor.remote_inference
                                and progress["state"] == "waiting"
                                and datetime.now(UTC) < datetime.fromisoformat(progress["deadline"])
                                and host.call_id == f"wait_{scope.graph.visit}_{progress['attempts']}"
                                and pending == {"call_id": host.call_id, "operation": name, "grant_id": grant.id,
                                                "arguments": host.arguments}
                                and pins["run_id"] == scope.graph.run_id and pins["visit"] == scope.graph.visit
                                and pins["node_id"] == scope.graph.node_id and pins["actor_id"] == scope.actor_id
                                and actor is not None and actor.enabled
                                and pins["actor_auth_version"] == actor.auth_version and pins["actor_role"] == actor.role
                                and pins["input_id"] == input_id and pins["manifest_digest"] == scope.graph.manifest_digest
                                and pins["policy_digest"] == scope.graph.policy_digest)
                    except (ValueError, TypeError, KeyError):
                        wait = False
                if not deterministic and not wait:
                    raise PermissionError("The active graph visit does not permit this operation.")
        # One pre-dispatch point for live authority, the engineering contract
        # (when present) and the durable target claim. A missing contract keeps
        # the existing connection policy; the claim still fences the dispatch.
        def validate_grants(current: list[Grant]) -> None:
            service.check_grants(scope, current)

        await service.database.authorize_goal_tool(
            scope, name, args, input_id=input_id, grant_id=grant.id, claim=claim,
            continuation=bool(scope.acceptance_continuation_id and scope.graph is None),
            validate_grants=validate_grants, connector_read=connector_read,
        )
        if effect is not None and claim:
            from .goals import Goals
            from .target_claims import inputs_digest

            admission = Goals.uncontracted_admission(scope, name, args, grant_id=grant.id)
            if admission is not None and admission.effect != "read":
                effect.claim_fence = (
                    admission.claim_target or admission.target, admission.effect,
                    inputs_digest(name, args, grant_id=grant.id),
                )
        return confirmed_issue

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
            raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
        host_result = evidence.host_result
        if host_result is not None:
            if set(host_result) != {"value"}:
                raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
            try:
                encoded = json.dumps(host_result["value"], ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()
                if len(encoded) > 256 * 1024:
                    raise ValueError("Result exceeds the retention limit.")
            except (TypeError, ValueError, OverflowError):
                raise ToolFailed(
                    "The confirmed connector result is unavailable and will not be repeated.",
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
            raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
        await self._check_reserved_output(scope, host_invocation, recovered)
        credentials = await self.connections.credentials_for_grant(
            grant, authorize=authorize, write=True,
        )
        return await self._retain_confirmed_result(
            scope, host_invocation, effect, recovered, credentials,
        )

    async def _check_reserved_output(self, scope: RunScope, host_invocation: HostInvocation | None,
                                     value: Any, ctx: RunContext[RunScope] | None = None) -> None:
        """The existing output reservation and strict NodeResult limit of each host call."""
        if scope.authority_id is None or scope.graph is None:
            return
        service = self.connections
        if host_invocation is None:
            from pydantic import TypeAdapter

            from .contracts import NativeToolInvocation

            if ctx is None:
                raise PermissionError("The connector result has no invocation context.")
            receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
            if len(TypeAdapter(Any).dump_json(value)) > receipt.output_hold:
                from .agent_graph_service import GraphBudgetExceeded

                raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")
            return
        from sqlalchemy import select

        from .agent_graph_contracts import DeterministicNode, PredicateWait, WaitNode
        from .agent_graph_models import AgentGraphReservation
        from .agent_graph_service import GraphBudgetExceeded

        identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}:output"
        if host_invocation.call_id.startswith("wait_"):
            parts = host_invocation.call_id.split("_")
            if len(parts) != 3 or parts[1] != str(scope.graph.visit) or not parts[2].isascii() or not parts[2].isdigit():
                raise PermissionError("Invalid retained wait invocation identity.")
            identity = f"{scope.graph.run_id}:wait:{scope.graph.visit}:{parts[2]}:output"
        async with service.database.sessions() as db:
            node = await service.database.graphs.connector_result_node(db, scope)
            row = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == scope.graph.run_id,
                AgentGraphReservation.kind == "output",
                AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
            ))
            if (not (isinstance(node, DeterministicNode)
                    or isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait))
                    or row is None or row.visit != scope.graph.visit or row.authority_id != scope.authority_id):
                raise PermissionError("The connector result has no retained output reservation.")
            if isinstance(node, DeterministicNode):
                result_bytes = len(service.database.graphs.deterministic_result(node, value).model_dump_json().encode())
            else:
                result_bytes = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
            if row.reserved_units is None or result_bytes > row.reserved_units:
                raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")

    async def _retain_confirmed_result(self, scope: RunScope, host_invocation: HostInvocation | None,
                                       effect: ConnectorEffect, result: Any, credentials: dict[str, Any],
                                       ctx: RunContext[RunScope] | None = None) -> Any:
        """One redaction and JSON projection for every retained host result."""
        from .presentation import redact
        from .settings import gateway_secret_values
        from .source_captures import credential_secrets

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

    async def call[T](
        self, operation: Callable[[Any], Awaitable[T]], *,
        authorize: Callable[[], Awaitable[None]] | None = None, recheck: bool = False,
        effect: ConnectorEffect | None = None,
    ) -> T:
        """Run a canonical helper off-loop, guarding each request when scoped.

        Reads may require a result recheck; writes must retain received evidence
        after revocation. A host continuation supplies its already-reserved
        effect so the same connector lifecycle records and reconciles the write.
        """
        invocation = _Invocation(self.connections.connectors, authorize, recheck=recheck, effect=effect)
        with dispatch_authorization(invocation.check if authorize is not None else None):
            return await source_database(invocation.run, operation)

    async def tool(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any], *,
                   ctx: RunContext[RunScope] | None = None,
                   host_invocation: HostInvocation | None = None) -> Any:
        """Execute a selected canonical tool without exposing helper rebinding."""
        service = self.connections
        if (ctx is None) == (host_invocation is None):
            raise ToolFailed("A single admitted invocation identity is required.")
        from app.capabilities import descriptor_for

        descriptor = descriptor_for(name)
        if descriptor is None or (descriptor.remote_inference and (
            ctx is None or scope.graph is None or scope.authority_id is None or agent_connector_operation(name) is None
        )):
            raise ToolFailed("This operation is not confirmed mechanical and cannot run without inference accounting.")
        from .remediation_admission import requires_host_only

        if requires_host_only(name) and host_invocation is None:
            raise PermissionError("This operation requires its deterministic host binding.")
        full_name = scoped_operation_name(grant.kind, grant.id, name)
        if host_invocation is not None:
            full_name, args = self._host_request(scope, grant, name, arguments, host_invocation)
            run_id, tool_call_id, current_input = (host_invocation.run_id, host_invocation.call_id,
                                                   host_invocation.input_id)
        else:
            assert ctx is not None
            if ctx.deps != scope:
                raise ToolFailed("The invocation does not match its admitted scope.")
            if not ConnectionPolicy.model_validate(grant.policy).allows(name):
                raise PermissionError("The selected account policy does not permit this operation.")
            run_id = str(ctx.run_id) if ctx.run_id else None
            tool_call_id = ctx.tool_call_id
            current_input = (ctx.metadata or {}).get("taskonaut_input_id") or input_identity(ctx)
            _, _, model, _ = TOOLS[name]
            # Forward supplied fields, not defaults that a provider may treat as edits.
            args = model.model_validate(arguments).model_dump(exclude_unset=True)
        if name == "gitlab_create_commit" and any(
            isinstance(action, dict) and action.get("workspace_path") is not None
            for action in args.get("actions", ())
        ):
            from app.gitlab import CreateCommit

            from .workspace_commit import resolve_workspace_commit

            args = await resolve_workspace_commit(
                CreateCommit.model_validate(args), await self._workspace_commit_reader(scope),
            )
        from .review_job_admission import REVIEW_JOB_OPERATION, review_job_target

        review_job = None
        if name == REVIEW_JOB_OPERATION:
            if host_invocation is None:
                raise PermissionError("Review job play requires a deterministic host visit.")
            review_job = await self._review_job_admission(scope, grant, host_invocation)
            expected = {
                "project_id": review_job.project_id, "job_id": review_job.job_id,
                "job_name": review_job.name, "pipeline_id": review_job.pipeline_id,
                "ref": review_job.ref, "sha": review_job.sha, "mr_iid": review_job.mr_iid,
                "source_branch": review_job.source_branch, "default_branch": review_job.default_branch,
                "protected": False,
            }
            if args != expected:
                raise PermissionError("The review job request differs from the saved authority.")
        from app.remediation import ADMISSION_OPERATION, COMMIT_OPERATION, PUBLICATION_OPERATIONS

        from .target_claims import inputs_digest

        comment_target = None
        if name == COMMENT_OPERATION:
            assert host_invocation is not None
            comment_target = await self._planfix_comment_admission(scope, grant, args, host_invocation)
        publication = (
            await self._remediation_publication(scope, grant, name, args, host_invocation)
            if host_invocation is not None and name in PUBLICATION_OPERATIONS else None
        )
        finding_digest = (
            inputs_digest(ADMISSION_OPERATION, publication.admission_args, grant_id=grant.id)
            if publication is not None else None
        )
        write = descriptor.write
        effect = None
        # An MCP session can open its GET stream alongside a POST. Both renew
        # the same target claim, so serialize this call's checks, not its I/O.
        authorization_lock = asyncio.Lock() if write else nullcontext()

        async def authorize(claim: bool = True) -> None:
            async with authorization_lock:
                if publication is not None and finding_digest is not None:
                    await service.database.target_claims.verify_finding_reservation(
                        scope, target=publication.target, intent=ADMISSION_OPERATION, digest=finding_digest,
                    )
                with database_phase("connector", "authorize", owned_tracer=service.database.tracer):
                    await self._authorize(
                        scope, grant, name, args, current_input, host_invocation, effect, ctx, claim=claim,
                    )

        try:
            await authorize()
        except TargetClaimBusy:
            if host_invocation is None or name not in OPERATIONS:
                raise
            from .models import Effect

            binding = ConnectorBinding(
                scope=scope, operation=name, grant_id=grant.id, run_id=run_id, call_id=tool_call_id,
                input_id=current_input, input_turn_id=host_invocation.input_turn_id,
            )
            async with service.database.sessions() as db:
                if await db.get(Effect, binding.effect_id()) is not None:
                    raise
            raise HostRefusal("target_busy") from None
        selected_names = None
        if name in PINNED_CONNECTOR_OPERATIONS:
            async with service.database.sessions() as db:
                node = await service.database.graphs.authorize(db, scope)
            selected_names = explicit_connector_selection(node, grant.id, name, args)
        if name == PREPARE_COMMIT_OPERATION:
            try:
                prepared = prepare_commit(args)
            except ConnectorError as error:
                raise HostRefusal(error.code) from None
            await self._check_reserved_output(scope, host_invocation, prepared, ctx)
            await authorize()
            return prepared
        if name == ADMISSION_OPERATION:
            from app.remediation import (
                FINDINGS_FIELD,
                PILOT_PROJECT,
                admission_result,
                destination_identity,
                finding_identity,
                remediation_target,
            )

            from .remediation_admission import publication_finding, validate_saved_remediation_source

            if (scope.graph is None or host_invocation is None or grant.read_only
                    or host_invocation.call_id != f"visit_{scope.graph.visit}"):
                raise PermissionError("This remediation admission requires the deterministic write grant.")
            async with service.database.sessions() as db:
                node = await service.database.graphs.authorize(db, scope)
                _, definition, _ = await service.database.graphs.definition_for(
                    db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                )
                outputs = await service.database.graphs.previous_outputs(db, scope.graph, definition)
            try:
                report = validate_saved_remediation_source(node, definition, outputs, args[FINDINGS_FIELD])
            except (TypeError, ValueError) as error:
                raise PermissionError(str(error)) from None
            packet = report.packet
            product = grant.policy.get('product') if isinstance(grant.policy, dict) else None
            base_url = product.get('base_url') if isinstance(product, dict) else None
            if not isinstance(base_url, str) or not base_url:
                raise PermissionError("The remediation admission has no confirmed GitLab destination.")
            destination = destination_identity(base_url, packet)
            reservations = []
            reserved = False
            finding_keys = dict.fromkeys(finding_identity(destination, packet, finding)
                                         for finding in packet[FINDINGS_FIELD])
            finding_key = publication_finding(definition)
            if finding_key is not None:
                if finding_key not in finding_keys:
                    raise PermissionError("The approved finding was not present in the saved report.")
                finding_keys = dict.fromkeys([finding_key])
            if report.sonar is not None:
                self._remediation_sonar_grant(scope, report.sonar)
                credentials = await service.credentials(scope, grant, write=True)

                async def confirm_default(bound: Any) -> None:
                    await bound.gitlab.confirm_remediation_default(
                        packet["default_branch"], packet["default_sha"], bound.gitlab.configuration(credentials),
                    )

                try:
                    await self.call(confirm_default, authorize=authorize, recheck=True)
                except ConnectorError as error:
                    raise ToolFailed(str(error)) from None
            for finding_key in finding_keys:
                target = remediation_target(finding_key)
                reservation = await service.database.target_claims.reserve_once(
                    scope, target=target, effect='write', intent=name,
                    digest=inputs_digest(name, args, grant_id=grant.id),
                )
                reserved = reserved or reservation.status == 'reserved'
                reservations.append({'finding_key': finding_key, 'target': target,
                                     'status': reservation.status})
            return admission_result(PILOT_PROJECT,
                                    'reserved' if reserved else 'already_reserved',
                                    reservations)
        sonar_link = None
        if publication is not None and publication.sonar is not None:
            sonar_link = await self._recheck_remediation_sonar(scope, publication.sonar, authorize)
        selected_instance = await service.instance_id_for_grant(grant)
        collection = None
        planned_reads = ()
        repository_id = None
        if name in CONTEXT_OPERATIONS:
            from app.context_contracts import ContextRequirements

            if (host_invocation is None or scope.graph is None
                    or host_invocation.call_id != f"visit_{scope.graph.visit}"):
                raise PermissionError("Context collection requires an admitted deterministic visit.")
            if CONTEXT_OPERATIONS[name] != grant.kind:
                raise ToolFailed("The context collection does not select this provider account.")
            collection = ContextRequirements.model_validate(args)
            if grant.kind == "github":
                from .github_workflow_types import RepositoryTarget
                from .product_github_routing import RepositoryGrant, resolve_grant

                github = await source_database(service.connectors.github.for_instance, selected_instance)
                repository_id = RepositoryGrant.model_validate(grant.policy["product"]).repository_id
                for facet in collection.facets:
                    if not facet.operation.startswith("github_"):
                        raise ToolFailed("A collection cannot mix provider accounts.")
                    selected = facet.arguments.model_dump(mode="json")
                    target = RepositoryTarget(repository=selected.get("repository", ""),
                                              repository_id=selected.get("repository_id") or repository_id)
                    resolved = await resolve_grant(service, scope, (grant,), target, facet.operation, writing=False)
                    if resolved.id != grant.id:
                        raise ToolFailed("The context target changed its selected account.")
                planned_reads = await source_database(github.context_operations, collection, repository_id=repository_id)
            else:
                adapter = getattr(service.connectors, grant.kind)
                planned_reads = await source_database(adapter.context_operations, collection)
            for operation, requested in planned_reads:
                validated = self._context_read(scope, grant, operation, requested)
                if scope.goal_contract is not None:
                    await service.database.authorize_goal_tool(scope, operation, validated, grant_id=grant.id)
        if scope.authority_id is not None and ctx is not None and not write:
            from sqlalchemy import select, update

            from .agent_graph_models import AgentGraphReservation
            from .contracts import NativeToolInvocation

            receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
            output_key = hashlib.sha256((receipt.reservation_identity + ":output").encode()).hexdigest()
            marker = hashlib.sha256(b"taskonaut/native-connector-dispatch-claimed/v1").hexdigest()
            async with service.database.sessions.begin() as db:
                await service.database.graphs.lock_run(db, receipt.root_id)
                row = await db.scalar(select(AgentGraphReservation).where(
                    AgentGraphReservation.turn_id == receipt.root_id,
                    AgentGraphReservation.kind == "output", AgentGraphReservation.identity == output_key,
                ))
                if row is None or row.result_digest is not None or row.settled_units is not None:
                    raise PermissionError("An earlier connector read cannot be safely repeated.")
                changed = await db.scalar(update(AgentGraphReservation).where(
                    AgentGraphReservation.id == row.id, AgentGraphReservation.result_digest.is_(None),
                    AgentGraphReservation.settled_units.is_(None),
                ).values(result_digest=marker).returning(AgentGraphReservation.id))
                if changed is None:
                    raise PermissionError("Another worker claimed this connector read.")
        bot_grant = grant.kind == "slack" and grant.policy["product"].get("access") == "bot"
        bot_history = grant.kind == "slack" and name in {"slack_channel", "slack_thread"} and (
            args.get("as_bot") is True or bot_grant
        )
        bot_only = grant.kind == "slack" and (name in {"slack_me", "slack_send"} or bot_history)
        if bot_grant and not bot_only:
            # A bot installation owns no shared user token: an as_bot=False
            # request would borrow the organization's user account instead.
            raise ToolFailed("The selected Slack bot reads and sends only as its own installation.")
        # The selected bot determines transport, not the retained request fingerprint.
        provider_args = {**args, "as_bot": True} if bot_history else args
        # The DM destination comes from this validated request, never from the
        # transport arguments; every request and the token mint revalidate the
        # same stored binding, so a handoff while waiting releases nothing.
        dm_channel: str | None = args["channel"] if bot_history else None

        async def request_authority() -> None:
            await authorize()
            if dm_channel is not None:
                await service.require_bot_dm(scope, grant, dm_channel)

        if bot_only:
            await service.check(scope, grant)
            if grant.policy["product"]["personal_owner"]:
                raise ToolFailed("Bot access requires the organization Slack account selection.")
            credentials = {}
            bot_token = await service.bot_token(scope, grant, authorize=request_authority)
        elif collection is not None and grant.kind == "github":
            # Resolve only the saved installation locally; token minting remains
            # inside the collector's guarded source budget.
            await authorize()
            credentials = await service.saved_source_credentials(grant)
            await authorize()
            bot_token = None
        else:
            credentials = await service.credentials(scope, grant, write=write)
            if name in PROJECT_WRITE_OPERATIONS:
                # Only this invocation is narrowed. The stored account and its grant never change.
                if credentials.get("account_scope") == "full":
                    credentials = {**credentials, "project_ids": [args["project"]]}
                    del credentials["account_scope"]
                elif args.get("project") is not None and credentials.get("project_ids") != [args["project"]]:
                    raise PermissionError("The requested project differs from the selected YouTrack grant.")
            bot_token = None
        invocation = _Invocation(
            service.connectors, request_authority, recheck=not write,
            owned_tracer=service.database.tracer,
            github_instance=selected_instance if grant.kind == "github" else None,
        )
        if name in OPERATIONS:
            from pydantic_ai.messages import ToolCallPart
            from pydantic_ai.tools import ToolDefinition

            from .connections import canonical_connection_operation
            from .effects import effect_id

            if not run_id or not tool_call_id:
                raise ToolFailed("Connector writes require the actual admitted run and call identity.")
            definition = ToolDefinition(name=full_name, metadata={"taskonaut_connection": {
                "operation": name, "grant_id": grant.id,
            }})
            canonical_connection_operation(scope, full_name, definition)
            binding = ConnectorBinding(scope=scope, operation=name, grant_id=grant.id,
                                       run_id=run_id, call_id=tool_call_id,
                                       input_id=current_input,
                                       input_turn_id=host_invocation.input_turn_id if host_invocation is not None else "")
            eff_id = (effect_id(ctx, ToolCallPart(full_name, arguments, tool_call_id=tool_call_id)) if ctx
                      else binding.effect_id())
            if host_invocation is not None:
                from .effects import EffectReceipts

                try:
                    await EffectReceipts(service.database).reserve(scope, eff_id, full_name, arguments, connector=binding)
                except ValueError:
                    raise ToolFailed("The connector call does not match its original request.") from None
            effect = ConnectorEffect(
                service.database, eff_id, binding, full_name, args if name in MCP_NAMES else arguments, authorize,
            )
            if name == "gitlab_create_merge_request" and host_invocation is not None:
                effect.publication_source_sha = host_invocation.publication_source_sha
            if host_invocation is not None and host_invocation.acceptance_submission is not None:
                effect.acceptance_submission = host_invocation.acceptance_submission
            if review_job is not None:
                from app.project_connections import gitlab_connection

                config = gitlab_connection(credentials)
                target = review_job_target(config, review_job.project_id, review_job.job_id)
                effect.once_fence = (target, "deploy", name, inputs_digest(name, expected))
            if comment_target is not None:
                effect.once_fence = (comment_target, "publish", name, inputs_digest(name, args))
            state, retained = await effect.retained_state()
            if state != "pending" or retained.phase != "reserved":
                await authorize(claim=False)
                if host_invocation is not None:
                    # The retained host result is the original proof of the
                    # action. A later state observation must not erase it, but
                    # a row with no confirming observation is never proof.
                    if (not any(item.outcome == "confirmed" for item in retained.observations)
                            or retained.host_result is None
                            or set(retained.host_result) != {"value"}):
                        raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
                    return retained.host_result["value"]
                return {"retained_effect": effect.identity,
                        "observation": retained.observations[-1].model_dump() if retained.observations else None,
                        "acknowledgement": retained.acknowledgement}
            invocation.effect = effect

        branch_issue = None
        if effect is not None and name == "gitlab_create_commit" and not args.get("branch"):
            from .gitlab_issue_proof import claimed_issue_key

            branch_issue = await claimed_issue_key(service.database, scope)

        async def operate(bound: Any) -> Any:
            if effect is not None and name in {"gitlab_create_commit", "gitlab_create_merge_request"}:
                from app.gitlab import GitLabRunProvenance

                from .links import session_url

                bound.gitlab.run_provenance = GitLabRunProvenance(
                    turn_id=effect.binding.scope.turn_id,
                    session_url=session_url(service.database.settings.public_url, effect.binding.scope.session_id),
                    effect_id=effect.identity,
                    claimed_issue_key=branch_issue,
                )

            async def authorize_read(operation: str, requested: dict[str, Any]) -> None:
                if operation not in {item[0] for item in planned_reads}:
                    raise PermissionError("The collector attempted an undeclared constituent operation.")

                async def verify() -> None:
                    await authorize()
                    validated = self._context_read(scope, grant, operation, requested)
                    if scope.goal_contract is not None:
                        await service.database.authorize_goal_tool(scope, operation, validated, grant_id=grant.id)

                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(verify(), invocation.loop))

            async def selected_credentials(selected: str):
                if selected != selected_instance:
                    raise ToolFailed("This operation did not select that provider instance.")
                await invocation.check()
                return credentials

            async def selected_slack(_run: Any = None, _capability: Any = None, *, instance_id: str | None = None):
                await invocation.check()
                owner = grant.policy["product"]["personal_owner"]
                if not owner or instance_id != selected_instance:
                    raise ToolFailed("This operation did not select that personal Slack instance.")
                return Selection(owner, None, None, name, credentials,
                                 instance=selected_instance, personal=True)

            async def selected_bot_token(instance_id: str):
                await invocation.check()
                if bot_token is None or instance_id != selected_instance:
                    raise ToolFailed("The bot account was not selected for this operation.")
                return bot_token

            # Native current-scope checks replace the old run-bound policy;
            # no fabricated source execution or legacy authority is introduced.
            bound.credentials = selected_credentials
            # An organization user selection has no bot authority; only the exact selected bot does.
            bound.slack_bot_token = selected_bot_token
            bound.allowed = lambda selected_name, **_kwargs: (
                selected_name in TOOLS and TOOLS[selected_name][0] == grant.kind
                and (not TOOLS[selected_name][1] or not grant.read_only)
            )
            bound.check_execution = lambda _run: None
            bound.guard = lambda *_args, **_kwargs: None
            bound.personal_slack.select = selected_slack
            bound.personal_slack.recheck = lambda _selection: None
            bound.slack_identities = copy.copy(service.identities)
            bound.slack_identities.connectors = bound
            bound.slack_identities.check_requester = lambda *_args, **_kwargs: None
            try:
                if name in WORK_OPERATIONS:
                    assert effect is not None
                    target = await effect.native(self._confirmed_tracker_issue(
                        scope, grant, args, action=name,
                        **({"current_effect_id": effect.identity} if name == STOP_OPERATION else {}),
                    ))
                    shared_account = grant.policy["product"].get("account_scope") == "full"
                    if name == CLOSE_DUPLICATE_OPERATION:
                        from .youtrack_duplicate import run_duplicate_close_operation

                        result = await run_duplicate_close_operation(
                            effect, target, await selected_credentials(selected_instance),
                            shared_account=shared_account,
                        )
                    else:
                        from .youtrack_claim import run_work_operation

                        result = await run_work_operation(
                            effect, target, await selected_credentials(selected_instance),
                            shared_account=shared_account,
                        )
                elif review_job is not None:
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))
                    result = await bound.gitlab.play_review_job(args, config, instance_id=selected_instance)
                elif comment_target is not None:
                    result = await bound.planfix.create_task_comment(
                        args, credentials=await selected_credentials(selected_instance),
                    )
                elif publication is not None:
                    gitlab_args = publication.provider_args
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))
                    if name == COMMIT_OPERATION:
                        result = await bound.gitlab.create_commit(gitlab_args, config, finding_key=gitlab_args["finding_key"])
                    else:
                        if sonar_link is not None:
                            gitlab_args = {**gitlab_args, "description": (
                                gitlab_args["description"].rstrip() + "\n\nSonarQube finding: " + sonar_link
                            ).lstrip()}
                        result = await bound.gitlab.remediation_merge_request(gitlab_args, config)
                elif collection is not None:
                    from app.context_contracts import ContextCollection

                    adapter = getattr(bound, grant.kind)
                    kwargs = ({"repository_id": repository_id} if grant.kind == "github"
                              else {"instance_id": selected_instance})
                    observed = await adapter.collect_context(collection, authorize_read=authorize_read, **kwargs)
                    observed = ContextCollection.model_validate(observed)
                    if {item.facet for item in observed.observations} != {item.name for item in collection.facets}:
                        raise ToolFailed("The collector did not account for every requested facet.")
                    expected = {item.name: item.operation for item in collection.facets}
                    if any(item.operation != expected[item.facet] or item.selected.provider != grant.kind
                           for item in observed.observations):
                        raise ToolFailed("The collector changed a requested source identity.")
                    return observed.model_dump(mode="json")
                elif name == "linear_my_issues":
                    return await bound.my_linear_issues(
                        {"active_user_id": scope.actor_id}, args, instance_id=selected_instance,
                    )
                else:
                    if bot_history:
                        await invocation.check()
                    personal_owner = grant.policy["product"]["personal_owner"]
                    result = await bound.call(
                        name, provider_args, instance_id=selected_instance, personal_owner=personal_owner,
                        run={"id": scope.session_id, "active_user_id": scope.actor_id}
                        if name in {"slack_me", "slack_send"} else None,
                    )
            except ConnectorError as error:
                if effect is not None:
                    await effect.record_error(error)
                    basis = _HOST_WRITE_REFUSALS.get((grant.kind, name, error.code))
                    if host_invocation is not None and basis is not None and error.dispatched is False:
                        state, evidence = await effect.retained_state()
                        if (state == "not_dispatched" and evidence.phase == "reserved"
                                and evidence.dispatch is None and evidence.observations
                                and evidence.observations[-1].outcome == "not_dispatched"
                                and evidence.observations[-1].basis == basis):
                            raise HostRefusal(error.code) from None
                reason = _HOST_READ_REFUSALS.get(name)
                if (host_invocation is not None and descriptor.effect == "read"
                        and reason is not None and error.code == reason):
                    raise HostRefusal(reason) from None
                if (host_invocation is not None and descriptor.effect == "read"
                        and name == VICTORIALOGS_INFERENCE_STREAM
                        and error.code in _VICTORIALOGS_READ_FAILURES):
                    status = error.status_code
                    if type(status) is not int or not 100 <= status <= 599:
                        status = None
                    raise HostRefusal(error.code, status_code=status) from None
                # Raising retains EffectReceipts' uncertain-write barrier.
                raise ToolFailed(str(error)) from None
            if write and isinstance(result, dict) and (
                result.get("outcome_uncertain") or result.get("error") or result.get("complete") is False
            ):
                raise ToolFailed("The provider did not confirm the complete action. Verify before retrying.")
            return result

        invocation_started_at = datetime.now(UTC)
        with dispatch_authorization(invocation.check):
            try:
                result = await source_database(invocation.run, operate)
            except HostRefusal:
                await authorize()
                raise
        if (
            name == "gitlab_merge_request" and grant.kind == "gitlab"
            and args.get("require_repair_branch") and isinstance(result, dict)
        ):
            from .gitlab_issue_proof import published_issue_key

            published = None
            if result.get("branch_issue_key") is None:
                published = await published_issue_key(
                    service.database, scope, grant, args, result,
                )
            result = {**result, "published_issue_key": published}
        if name in MCP_NAMES:
            await authorize(claim=False)
            if selected_names is not None and is_catalog_request(args):
                result = {
                    "tools": [tool for tool in result["tools"] if tool["name"] in selected_names],
                    **({"nextCursor": result["nextCursor"]} if result.get("nextCursor") else {}),
                }
        invocation_finished_at = datetime.now(UTC)

        await self._check_reserved_output(scope, host_invocation, result, ctx)
        if host_invocation is not None and effect is not None:
            retained = await effect.retained()
            if not retained.observations or retained.observations[-1].outcome != "confirmed":
                raise ToolFailed("The connector action is not confirmed and will not be repeated.")
            if name == "gitlab_api_write":
                from app.gitlab import redacted_evidence

                result = redacted_evidence(result)
            result = await self._retain_confirmed_result(scope, host_invocation, effect, result, credentials, ctx)
        if not write:
            await authorize()
        if run_id and tool_call_id and not write:
            from .source_captures import CaptureBinding, capture_result

            binding = CaptureBinding(scope, grant, run_id, tool_call_id, name,
                                     current_input, invocation_started_at, invocation_finished_at)
            await capture_result(service, ctx, binding, args, result, credentials, host_invocation=host_invocation)
            await authorize()
        return result
