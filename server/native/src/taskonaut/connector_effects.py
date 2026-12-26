"""Connector provenance in the existing Effect row; one permanent dispatch claim."""

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Literal

from app.connector_errors import ConnectorError
from app.connector_outcomes import Basis, ConnectorObservation, Outcome
from app.integrations.effects import OPERATION_EFFECTS
from app.mcp_tools import MCP_NAMES, MCP_OPERATIONS
from app.piping_mcp import MCP_OPERATION
from app.planfix import COMMENT_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .contracts import RunScope
from .database import Database
from .models import Effect, Turn, User, now

OPAQUE_MCP_OPERATIONS = MCP_NAMES - {MCP_OPERATIONS["toolbox"]}

# Reconcile reauthorizes a read of the same admitted grant, never the original write.
RECONCILIATION_READS: dict[str, str] = {
    **{name: rule.reconciliation_read for name, rule in OPERATION_EFFECTS.items()
       if rule.reconciliation_read is not None},
    COMMENT_OPERATION: "planfix_task_comments",
    "ssh_file_write": "ssh_identity",
    "ssh_service_restart": "ssh_service_status",
    "kubernetes_patch": "kubernetes_get",
    "api_write": "api_read",
}
MANUAL_RECONCILIATION_OPERATIONS = frozenset(
    name for name, rule in OPERATION_EFFECTS.items() if rule.reconciliation_read is None
) | OPAQUE_MCP_OPERATIONS
"""The requester checks the remote service before repeating an opaque call."""
OPERATIONS = frozenset(RECONCILIATION_READS) | MANUAL_RECONCILIATION_OPERATIONS

RETIRED_PIPING_LAUNCH = "piping_playbook_launch"
"""The historical Piping playbook launch operation: retained receipts only, never dispatched."""
RETIRED_PIPING_LAUNCH_STATUSES = frozenset({
    "queued", "leased", "dispatching", "running", "succeeded", "failed",
    "canceled", "timed_out", "unreported",
})
_RETIRED_PIPING_LAUNCH_WIRE = "piping\\_playbook\\_%\\_launch"
_RETIRED_PIPING_GROUP = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


class ConnectorBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: RunScope
    operation: str
    grant_id: str
    run_id: str
    call_id: str
    input_id: str | None
    # The host continuation binds the one origin frontier explicitly. Ordinary
    # model/graph receipts leave it empty and keep their prior identity.
    input_turn_id: str = ""

    def effect_id(self) -> str:
        return hashlib.sha256(f"{self.scope.turn_id}:{self.run_id}:{self.call_id}".encode()).hexdigest()


class ConnectorDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_targets: tuple[str, ...] = ()
    method: Literal["POST", "PUT", "PATCH", "DELETE"]
    path: str
    payload: dict[str, Any]
    params: dict[str, Any] | None = None
    before: dict[str, Any] | None
    desired: dict[str, Any]
    claimed_at: str


class ConnectorStep(BaseModel):
    """One external step recorded before dispatch under the same effect."""

    model_config = ConfigDict(extra="forbid")
    name: Literal["transition", "stamp", "comment"]
    method: Literal["POST"]
    path: str
    payload: dict[str, Any]
    params: dict[str, Any] | None = None
    claimed_at: str
    acknowledgement: dict[str, Any] | None = None


class ConnectorEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connector_version: Literal[1] = 1
    binding: ConnectorBinding
    requester_auth_version: int
    requester_role: str
    phase: Literal["reserved", "dispatch_claimed", "confirmed"] = "reserved"
    dispatch: ConnectorDispatch | None = None
    acknowledgement: dict[str, Any] | None = None
    observations: list[ConnectorObservation] = []
    readbacks: list[dict[str, Any] | None] = []
    manual: list[dict[str, str]] = []
    progress: list[ConnectorStep] = Field(default_factory=list)
    host_result: dict[str, Any] | None = None

    def proves_refusal(self, basis: str) -> bool:
        return (
            self.phase == "reserved" and self.dispatch is None
            and self.acknowledgement is None and self.host_result is None
            and self.readbacks == [None] and not self.progress and not self.manual
            and len(self.observations) == 1
            and self.observations[0].outcome == "not_dispatched"
            and self.observations[0].basis == basis
        )


def load_evidence(database: Database, row: Effect) -> ConnectorEvidence:
    if not row.resolution:
        raise ToolFailed("This action has no host-bound connector provenance. It cannot be dispatched or reconciled.")
    try:
        return ConnectorEvidence.model_validate_json(database.security.unseal(row.resolution))
    except ValueError as error:
        raise ToolFailed("This action has no valid host-bound connector provenance.") from error


def retired_piping_launch_acknowledgement(value: Any) -> dict[str, str] | None:
    """The bounded provider receipt of one retired playbook launch, or nothing if unknown."""
    if not isinstance(value, dict) or set(value) != {"group_id", "status"}:
        return None
    group, status = value["group_id"], value["status"]
    if (not isinstance(group, str) or _RETIRED_PIPING_GROUP.fullmatch(group) is None
            or not isinstance(status, str) or status not in RETIRED_PIPING_LAUNCH_STATUSES):
        return None
    return {"group_id": group.lower(), "status": status}


def retired_piping_launch_unknown(value: Any) -> bool:
    """Whether a retained launch receipt is a claimed dispatch with no provider evidence."""
    if not isinstance(value, dict):
        return False
    binding = value.get("binding")
    if not isinstance(binding, dict) or binding.get("operation") != RETIRED_PIPING_LAUNCH:
        return False
    return value.get("phase") != "reserved" and retired_piping_launch_acknowledgement(
        value.get("acknowledgement")) is None


async def _require_retired_launches_clear(database: Database, db: AsyncSession) -> None:
    """Fail closed while one retained playbook launch lacks a provider acknowledgement."""
    rows = (await db.scalars(select(Effect).where(or_(
        Effect.tool_name == RETIRED_PIPING_LAUNCH,
        Effect.tool_name.like(_RETIRED_PIPING_LAUNCH_WIRE, escape="\\"),
    )))).all()
    for row in rows:
        try:
            evidence = load_evidence(database, row)
            scope = evidence.binding.scope
            if (evidence.binding.operation != RETIRED_PIPING_LAUNCH
                    or (scope.session_id, scope.turn_id, scope.actor_id)
                    != (row.session_id, row.turn_id, row.actor_id)):
                raise ValueError("Unexpected retired launch binding.")
        except (ToolFailed, InvalidToken, ValueError):
            raise ConnectorError(
                "A retired Piping launch has unreadable retained authority.",
                code="retired_launch_hold", dispatched=False,
            ) from None
        if evidence.phase == "reserved":
            continue
        if retired_piping_launch_acknowledgement(evidence.acknowledgement) is None:
            raise ConnectorError(
                "An earlier Piping launch has an unknown outcome.",
                code="retired_launch_hold", dispatched=False,
            )


class ConnectorEffect:
    def __init__(self, database: Database, identity: str, binding: ConnectorBinding,
                 name: str, arguments: dict[str, Any], authorize: Callable[[], Awaitable[None]], *,
                 retained_fingerprint: str | None = None):
        self.database, self.identity, self.binding = database, identity, binding
        self.name, self.arguments, self.authorize = name, arguments, authorize
        # Only the authenticated reconciler supplies the original row's hash:
        # general API argument evidence deliberately omits secret field values.
        self.retained_fingerprint = retained_fingerprint
        # The pre-dispatch authorization records the exact canonical target,
        # effect and inputs digest of this dispatch for an in-transaction recheck.
        self.claim_fence: tuple[str, str, str] | None = None
        self.once_fence: tuple[str, str, str, str] | None = None
        self.release_guard: Callable[[AsyncSession], Awaitable[None]] | None = None
        self.delivery_constraint: dict[str, Any] | None = None
        self.publication_source_sha: str | None = None
        self.acceptance_submission: Any | None = None
        self.loop = asyncio.get_running_loop()
        self.before: dict[str, Any] | None = None
        self.desired: dict[str, Any] | None = None

    async def native[T](self, operation: Coroutine[Any, Any, T]) -> T:
        if asyncio.get_running_loop() is self.loop:
            return await operation
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(operation, self.loop))

    def validate(self, row: Effect) -> ConnectorEvidence:
        fingerprint = self.retained_fingerprint or hashlib.sha256(
            f"{self.name}:{json.dumps(self.arguments, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        value = load_evidence(self.database, row)
        if (row.session_id, row.turn_id, row.actor_id, row.tool_name, row.fingerprint) != (
            self.binding.scope.session_id, self.binding.scope.turn_id, self.binding.scope.actor_id,
            self.name, fingerprint,
        ) or value.binding != self.binding:
            raise ToolFailed("The connector call does not own its admitted effect identity.")
        return value

    async def retained(self) -> ConnectorEvidence:
        _, evidence = await self.retained_state()
        return evidence

    async def retained_state(self) -> tuple[str, ConnectorEvidence]:
        return await self.native(self._retained_state())

    async def _retained_state(self) -> tuple[str, ConnectorEvidence]:
        async with self.database.sessions() as db:
            row = await db.get(Effect, self.identity)
            if row is None:
                raise ToolFailed("This connector write has no durable reservation.")
            return row.state, self.validate(row)

    async def check_requester(self) -> None:
        value = await self.retained()
        actor = await self.database.user(self.binding.scope.actor_id)
        if actor.auth_version != value.requester_auth_version or actor.role != value.requester_role:
            raise PermissionError("The connector requester's original role authority changed.")
        authority_turn = self.binding.input_turn_id or self.binding.scope.turn_id
        async with self.database.sessions() as db:
            current_input = await self.database.goals.acceptance_input_frontier(db, authority_turn)
        if current_input != (self.binding.input_id or authority_turn):
            raise PermissionError("New guidance superseded this connector operation's input.")

    async def prepare(self, before: dict[str, Any] | None, desired: dict[str, Any]) -> None:
        self.before, self.desired = before, desired

    async def record_error(self, error: ConnectorError) -> None:
        retained = await self.retained()
        if retained.phase == "reserved" and error.dispatched is False:
            await self.observe("not_dispatched", "stale_before_image" if error.code == "stale_before_image"
                               else "refused", None)
        elif not retained.observations:
            await self.observe("unknown", "insufficient_evidence", None)

    async def claim(self, method: str, path: str, payload: dict[str, Any], *, params: dict[str, Any] | None = None,
                    step: Literal["transition", "stamp", "comment"] | None = None) -> None:
        await self.native(self._claim(method, path, payload, params=params, step=step))

    async def _claim(self, method: str, path: str, payload: dict[str, Any], *, params: dict[str, Any] | None = None,
                     step: Literal["transition", "stamp", "comment"] | None = None) -> None:
        if method not in {"POST", "PUT", "PATCH", "DELETE"}:
            raise ToolFailed("Invalid connector dispatch method.")
        from app.integrations.gitlab import PUSH_JOB_OPERATION, REFRESH_OPERATION, REVIEW_JOB_OPERATION

        if self.binding.operation == PUSH_JOB_OPERATION and self.once_fence is None:
            raise ToolFailed("A push job dispatch requires its permanent physical-job fence.")
        if self.binding.operation == REVIEW_JOB_OPERATION and self.once_fence is None:
            raise ToolFailed("A review job dispatch requires its permanent physical-job fence.")
        if self.binding.operation == COMMENT_OPERATION and self.once_fence is None:
            raise ToolFailed("A Planfix comment requires its permanent publication fence.")
        await self.authorize()
        if self.binding.operation == REFRESH_OPERATION and (self.once_fence is None or self.claim_fence is None):
            raise ToolFailed("A source refresh requires both the branch claim and a permanent source-head fence.")
        claim_targets = []
        if self.claim_fence is not None:
            target, effect, digest = self.claim_fence
            await self.database.target_claims.verify_holder(
                self.binding.scope, target=target, digest=digest, effect=effect,
            )
            claim_targets.append(target)
            if self.binding.operation == "gitlab_create_commit" and "start_sha" in payload:
                from .integrations.targets import connector_claim_target

                # The adapter names the branch after admission. Fence that name
                # before POST as well as the original intent, even if the reply is lost.
                if not self.desired or payload.get("branch") != self.desired.get("branch"):
                    raise ToolFailed("The commit branch does not match the prepared change.")
                branch_target = connector_claim_target(
                    self.binding.operation, self.desired, grant_id=self.binding.grant_id, provider="gitlab",
                )
                if not branch_target.startswith(f"grant:{self.binding.grant_id}:gitlab-branch:"):
                    raise ToolFailed("The prepared commit lacks an isolated branch.")
                await self.database.target_claims.claim(
                    self.binding.scope, target=branch_target, digest=digest, effect=effect,
                    intent=self.binding.operation,
                )
                claim_targets.append(branch_target)
        async with self.database.sessions.begin() as db:
            # One barrier before any new Piping dispatch: a retained launch
            # without provider evidence fences every tools/call, independent of
            # the selected grant. tools/list is a catalog read and stays possible.
            if self.binding.operation == MCP_OPERATION and not (
                    isinstance(payload, dict) and payload.get("method") == "tools/list"):
                await _require_retired_launches_clear(self.database, db)
            row = await db.get(Effect, self.identity)
            if row is None:
                raise ToolFailed("This connector write has no durable reservation.")
            value = self.validate(row)
            if row.state != "pending" or value.phase != "reserved" or self.desired is None:
                raise ToolFailed("This connector call was already claimed or settled. It will never be resent.")
            if self.release_guard is not None:
                await self.release_guard(db)
            if self.once_fence is not None:
                target, effect, intent, digest = self.once_fence
                reservation = await self.database.target_claims.reserve_once(
                    self.binding.scope, target=target, effect=effect, intent=intent, digest=digest, db=db,
                )
                if reservation.status != "reserved":
                    if self.binding.operation == COMMENT_OPERATION:
                        raise ConnectorError(
                            "This Planfix comment intent is already reserved. No comment was resent.",
                            code="already_reserved", dispatched=False,
                        )
                    raise ToolFailed("This target was already reserved for a dispatch. It will never be resent.")
            value.phase = "dispatch_claimed"
            value.dispatch = ConnectorDispatch.model_validate({
                "claim_targets": claim_targets,
                "method": method, "path": path, "payload": payload, "params": params,
                "before": self.before, "desired": self.desired, "claimed_at": now(),
            })
            if step is not None:
                if any(item.name == step for item in value.progress):
                    raise ToolFailed("This connector step was already claimed and will never be repeated.")
                value.progress.append(ConnectorStep(
                    name=step, method=method, path=path, payload=payload, params=params, claimed_at=now(),
                ))
            won = await db.scalar(update(Effect).where(
                Effect.id == row.id, Effect.state == "pending", Effect.resolution == row.resolution,
            ).values(resolution=self.database.security.seal(value.model_dump_json())).returning(Effect.id))
            if won is None:
                raise ToolFailed("Another worker claimed this connector call. It will never be resent.")

    async def record_progress(self, name: Literal["transition", "stamp", "comment"], method: str, path: str,
                              payload: dict[str, Any], *, params: dict[str, Any] | None = None) -> None:
        await self.native(self._record(progress=ConnectorStep(
            name=name, method=method, path=path, payload=payload, params=params, claimed_at=now(),
        )))

    async def confirm_progress(self, name: Literal["transition", "stamp", "comment"],
                               acknowledgement: dict[str, Any]) -> None:
        await self.native(self._record(progress_ack=(name, acknowledgement)))

    async def acknowledge(self, value: dict[str, Any]) -> None:
        await self.native(self._record(ack=value))

    async def observe(self, outcome: Outcome, basis: Basis, value: dict[str, Any] | None,
                      *, host_result: dict[str, Any] | None = None) -> None:
        observed_at = now()
        await self.native(self._record(observation=ConnectorObservation(
            outcome=outcome, basis=basis, observed_at=observed_at,
        ), readback=value, host_result=host_result))
        if outcome == "confirmed" and value is not None and "_publication" in value:
            await self.native(self._project_publication(value, observed_at))

    async def _project_publication(self, value: dict[str, Any], observed_at: str) -> None:
        from .pr_publications import GITLAB_PUBLICATION_OPERATIONS, persist_gitlab_publication

        operation = self.binding.operation
        if operation not in GITLAB_PUBLICATION_OPERATIONS:
            return
        scope = self.binding.scope
        grant = next((grant for grant in scope.grants if grant.id == self.binding.grant_id), None)
        if grant is None or grant.kind != "gitlab" or grant.read_only:
            return
        try:
            async with self.database.sessions() as db:
                model = await db.scalar(select(Turn.model).where(Turn.id == scope.turn_id))
            await persist_gitlab_publication(self.database, scope, grant, operation, value, observed_at,
                                             model=model or scope.model)
        except Exception:  # Accounting must not turn an observed write into a failed delivery.
            import logging

            logging.getLogger(__name__).warning(
                "Confirmed GitLab publication accounting is incomplete.", exc_info=True,
            )

    async def retain_host_result(self, result: Any) -> None:
        await self._record(host_result={"value": result})

    async def _record(self, *, ack: dict[str, Any] | None = None,
                      observation: ConnectorObservation | None = None,
                      readback: dict[str, Any] | None = None,
                      host_result: dict[str, Any] | None = None,
                      progress: ConnectorStep | None = None,
                      progress_ack: tuple[Literal["transition", "stamp", "comment"], dict[str, Any]] | None = None,
                      ) -> None:
        # CAS merges manual/parallel observations without erasing immutable dispatch.
        # Contention is bounded and fails closed, never retrying provider I/O.
        for _ in range(8):
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, self.identity)
                if row is None:
                    raise ToolFailed("The connector reservation is unavailable.")
                value = self.validate(row)
                if ack is not None:
                    if value.phase != "dispatch_claimed" or value.acknowledgement not in (None, ack):
                        raise ToolFailed("Connector acknowledgement does not match the retained attempt.")
                    value.acknowledgement = ack
                if observation is not None:
                    if observation.outcome == "not_dispatched" and value.phase != "reserved":
                        return  # A refusal cannot settle a previously claimed unknown operation.
                    if (self.binding.operation == "youtrack_issue_stop" and observation.outcome == "unknown"
                            and any(item.outcome == "confirmed" for item in value.observations)):
                        return
                    value.observations.append(observation)
                    value.readbacks.append(readback)
                    if observation.outcome == "confirmed" and value.phase == "reserved":
                        # A write that resolved by reading an existing resource never
                        # dispatched a mutation; settle the phase so a late reconcile
                        # cannot overwrite the positive evidence with not_dispatched.
                        value.phase = "confirmed"
                if progress is not None:
                    if any(item.name == progress.name for item in value.progress):
                        raise ToolFailed("This connector step was already claimed and will never be repeated.")
                    value.progress.append(progress)
                if progress_ack is not None:
                    name, acknowledgement = progress_ack
                    matches = [item for item in value.progress if item.name == name]
                    if len(matches) != 1 or matches[0].acknowledgement is not None:
                        raise ToolFailed("The connector step acknowledgement does not match.")
                    matches[0].acknowledgement = acknowledgement
                if host_result is not None:
                    newly_confirmed = (
                        observation is not None and observation.outcome == "confirmed"
                        and value.phase in {"dispatch_claimed", "confirmed"}
                        and row.state in {"pending", "failed"}
                    )
                    already_confirmed = (
                        row.state == "confirmed"
                        and any(item.outcome == "confirmed" for item in value.observations)
                    )
                    if not (newly_confirmed or already_confirmed):
                        raise ToolFailed("The confirmed connector result cannot be retained safely.")
                    if value.host_result not in (None, host_result):
                        raise ToolFailed("The confirmed connector result cannot be replaced.")
                    value.host_result = host_result
                changes: dict[str, Any] = {"resolution": self.database.security.seal(value.model_dump_json())}
                if (observation is not None and row.state in {"pending", "failed"}
                        and observation.outcome in {"confirmed", "not_dispatched"}):
                    changes.update(state=observation.outcome, settled_at=now())
                won = await db.scalar(update(Effect).where(
                    Effect.id == row.id, Effect.state == row.state, Effect.resolution == row.resolution,
                ).values(**changes).returning(Effect.id))
                if won is not None:
                    return
        raise ToolFailed("Connector evidence changed concurrently. Retained dispatch will not be repeated.")


class EffectReconcileResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)
    effect_id: str
    observation: ConnectorObservation


async def reconcile_effect(database: Database, service: Any, user: User, identity: str) -> EffectReconcileResult:
    """Authenticated settled-origin observation; no synthetic running scope or write."""
    async with database.sessions() as db:
        row = await db.get(Effect, identity)
        if row is None or not await database.same_person(db, user, row.actor_id):
            raise HTTPException(404, "Action not found.")
        session_id = row.session_id
        value = load_evidence(database, row)
        arguments = json.loads(database.security.unseal(row.arguments))
        fingerprint = row.fingerprint
        name = row.tool_name
    await database.prefetch_session_audiences(user, [session_id])
    binding, scope = value.binding, value.binding.scope
    if binding.operation not in OPERATIONS:
        raise HTTPException(409, "This connector operation cannot be reconciled.")
    grant = next((g for g in scope.grants if g.id == binding.grant_id), None)
    if grant is None:
        raise HTTPException(403, "The original selected grant is unavailable.")

    async def authorize() -> None:
        async with database.sessions() as db:
            current_user = await db.get(User, user.id)
            actor = await db.get(User, scope.actor_id)
            row = await db.get(Effect, identity)
            turn = await db.get(Turn, scope.turn_id)
            if (current_user is None or not current_user.enabled or current_user.auth_version != user.auth_version
                    or actor is None or not actor.enabled or actor.auth_version != value.requester_auth_version
                    or actor.role != value.requester_role or row is None
                    or not await database.same_person(db, current_user, actor.id)):
                raise HTTPException(403, "The original requester authority changed.")
            session = await database.allowed_session(db, scope.session_id, current_user)
            if session.active_turn:
                raise HTTPException(409, "Stop or finish the active task before reconciling its actions.")
            if (turn is None or turn.session_id != scope.session_id or turn.actor_id != scope.actor_id
                    or turn.status not in {"completed", "failed", "stopped"} or session.archived
                    or row.state not in {"pending", "failed", "confirmed"}):
                raise HTTPException(409, "The original action is not available for observation.")
            await database._check_product_turn(db, turn, scope.product_grant)
            await database.swarms.authorize(db, turn, scope=scope)
            review = await database.acceptance.authorize_reviewer(db, scope)
            if scope.acceptance_review_id != (review.submission_id if review else None) or review is not None:
                raise HTTPException(403, "This execution role cannot reconcile connector effects.")
            goal = await database.goals.authorize(db, turn, observe_ended_turn=True)
            if scope.goal_generation != (goal.generation if goal else None) or scope.goal_contract != (
                database.goals.contract(goal) if goal else None
            ):
                raise HTTPException(403, "The original goal authority changed.")
            if await database.scope_grants(db, scope, session) != scope.grants:
                raise HTTPException(403, "The original account grants changed.")
            if await db.scalar(select(Turn.id).where(
                Turn.session_id == session.id, Turn.created_at > turn.created_at,
                Turn.id != (binding.input_id or turn.id),
                or_(Turn.status != "included", Turn.parent_turn.is_distinct_from(turn.id)),
            ).limit(1)) or await database.goals.acceptance_input_frontier(db, turn.id) != (binding.input_id or turn.id):
                raise HTTPException(409, "New input superseded this action's observation authority.")
            # Reauthorize a read, not the original write. The immutable saved
            # grant remains selected; current credentials must match it exactly.
            read_name = RECONCILIATION_READS.get(binding.operation)
            if read_name is None:
                raise HTTPException(409, "This operation has no reconciliation read.")
            database.goals.authorize_tool(scope, read_name, arguments, scope.grants, grant_id=grant.id)

    await authorize()
    effect = ConnectorEffect(database, identity, binding, name, arguments, authorize,
                             retained_fingerprint=fingerprint)
    value = await effect.retained()
    if ((value.phase == "confirmed" or binding.operation == "youtrack_issue_stop")
            and value.observations and value.observations[-1].outcome == "confirmed"):
        return EffectReconcileResult(effect_id=identity, observation=value.observations[-1])
    if binding.operation == "youtrack_issue_stop" and value.phase == "dispatch_claimed" and value.dispatch is not None:
        # Reconciliation has read authority only; stop completion requires the
        # deterministic host's full write eligibility and current scope.
        await effect.observe("unknown", "insufficient_evidence", None)
        retained = await effect.retained()
        return EffectReconcileResult(effect_id=identity, observation=retained.observations[-1])
    if value.phase != "dispatch_claimed" or value.dispatch is None:
        await effect.observe("not_dispatched", "refused", None)
    else:
        from .product_connector_execution import _Invocation
        instance_id = await service.instance_id_for_grant(grant)
        async with service.connectors.locks[instance_id]:
            credentials = await service.credentials_for_grant(grant, authorize=authorize)
            invocation = _Invocation(service.connectors, authorize, recheck=True)
            dispatch = value.dispatch.model_dump()

            async def observe(bound: Any) -> Any:
                adapter = getattr(bound, grant.kind)
                if grant.kind == "gitlab":
                    return await adapter.reconcile(binding.operation, dispatch, value.acknowledgement, credentials=credentials)
                return await adapter.reconcile(dispatch, value.acknowledgement, credentials=credentials)

            from app.db import database as source_database
            outcome, basis, readback = await source_database(invocation.run, observe)
            await authorize()
            await effect.observe(outcome, basis, readback)
    retained = await effect.retained()
    return EffectReconcileResult(effect_id=identity, observation=retained.observations[-1])
