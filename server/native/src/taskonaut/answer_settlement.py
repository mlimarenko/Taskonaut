"""Accept answers and verify persistent workspace availability without snapshots.

Temporal retains the existing activity identities and ordering. This module owns
result acceptance and failure/Stop settlement. Runner health is checked outside
the publication transaction and never authorizes an empty storage replacement.
"""

import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any, Literal, Protocol

import httpx
from fastapi import HTTPException
from grpclib.const import Status
from grpclib.exceptions import GRPCError
from pydantic_ai import ConversationTypeAdapter
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError
from sqlalchemy import literal, select, update

from .contracts import PREPARED_TURN, WORKSPACE_REF, RunScope
from .failed_action_attempts import settle_failed_action_attempts
from .failure_diagnostics import FAILURE_KIND, safe_failure_metadata
from .models import Event, Message, Session, Turn, now
from .workspace_providers import COMPUTER_PROVIDERS
from .workspace_recovery import (
    locked_scope,
    pending_checkpoint,
    require_settled,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database

logger = logging.getLogger(__name__)
SNAPSHOT_WARNING = (
    "Your answer and saved downloads are safe, but workspace availability could not be verified. "
    "No computer was captured, restored or replaced."
)


def transient_checkpoint_error(error: Exception) -> bool:
    if isinstance(error, GRPCError):
        return error.status in {Status.UNAVAILABLE, Status.DEADLINE_EXCEEDED, Status.RESOURCE_EXHAUSTED}
    return isinstance(error, (
        TimeoutError, ConnectionError, httpx.TransportError,
    ))


class SnapshotCapture(Protocol):
    async def capture(self, reference: WorkspaceRef, *, require_live: bool) -> str: ...


class ProviderSnapshots:
    def __init__(self, database: Database):
        self.database = database

    async def capture(self, reference: WorkspaceRef, *, require_live: bool) -> str:
        raise RuntimeError("Retained computers are read-only; filesystem capture is disabled")


def answer_fingerprint(
    scope: RunScope, *, conversation: str, output: str, workspace: dict[str, Any] | None,
    usage: dict[str, Any], deferred: bool = False, checkpoint_workspace: bool = False,
) -> str:
    result_identity = {
        "conversation": conversation, "output": output, "workspace": workspace,
        "usage": usage, "deferred": deferred,
    }
    if checkpoint_workspace:
        result_identity["checkpoint_workspace"] = True
    if deferred and scope.background_delegation:
        result_identity["background_agents"] = scope.background_agents
    return hashlib.sha256(json.dumps(result_identity, sort_keys=True).encode()).hexdigest()


class AnswerSettlement:
    def __init__(self, database: Database, *, snapshots: SnapshotCapture | None = None):
        self.database = database
        self.snapshots = snapshots if snapshots is not None else ProviderSnapshots(database)

    async def save_computer(self, turn_id: str, reference: dict | None, *, product: bool) -> None:
        if not reference:
            await self.settle(turn_id)
            return
        ref = WORKSPACE_REF.validate_python(reference)
        if ref.provider in {"modal", "lambda", "docker"}:
            async with self.database.sessions() as db:
                turn = await db.get(Turn, turn_id)
                if turn is None or not turn.preparation:
                    raise ValueError("The saved answer has no authorized preparation.")
                preparation = turn.preparation
                prepared = PREPARED_TURN.validate_json(self.database.security.unseal(turn.preparation))
            async with self.database.sessions.begin() as db:
                session, turn = await locked_scope(self.database, db, prepared.scope, status=("saving", "waiting"))
                if (turn.preparation != preparation or prepared.workspace != reference
                        or json.loads(session.workspace or "null") != reference
                        or session.workspace_scope != prepared.scope.workspace_key):
                    raise PermissionError("The retained workspace authority changed before settlement.")
                await require_settled(db, session.id)
                if turn.status == "saving":
                    await self._settle_answer(db, turn, session)
            return
        if ref.provider == "runner":
            from .runner_contracts import RunnerScope
            from .runner_control import ObservationError, RunnerControl

            async with self.database.sessions() as db:
                turn = await db.get(Turn, turn_id)
                if turn is None or not turn.preparation:
                    raise ValueError("The saved answer has no authorized preparation.")
                prepared = PREPARED_TURN.validate_json(self.database.security.unseal(turn.preparation))
            scope = prepared.scope
            async with self.database.sessions.begin() as db:
                session, turn = await locked_scope(self.database, db, scope, status="saving")
                if json.loads(session.workspace or "null") != reference or session.workspace_scope != scope.workspace_key:
                    raise PermissionError("The workspace authority changed before settlement.")
                await require_settled(db, session.id)
                revision, preparation = session.revision, turn.preparation
            warning = None
            try:
                await RunnerControl(self.database.settings, database=self.database, session_id=scope.session_id).get(
                    ref.id, scope=RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key),
                )
            except (ObservationError, WorkspaceUnavailableError, PermissionError, ValueError):
                logger.warning("Runner availability could not be verified for turn %s", turn_id)
                warning = "The answer is saved, but the persistent workspace is unavailable or could not be verified."
            async with self.database.sessions.begin() as db:
                session, turn = await locked_scope(self.database, db, scope, status="saving")
                if (json.loads(session.workspace or "null") != reference or session.workspace_scope != scope.workspace_key
                        or session.revision != revision or turn.preparation != preparation):
                    raise PermissionError("The workspace changed during settlement.")
                await require_settled(db, session.id)
                await self._settle_answer(db, turn, session, warning=warning)
            return
        if ref.provider == "local":
            # Local workspaces are used only by deterministic supplementary tests.
            await self.settle(turn_id)
            return
        raise ValueError("Unsupported workspace provider")

    async def save_result(
        self, scope: RunScope, *, conversation: str, output: str,
        workspace: dict[str, Any] | None, usage: dict[str, Any],
        deferred: bool = False,
        checkpoint_workspace: bool = False,
    ) -> bool:
        fingerprint = answer_fingerprint(
            scope, conversation=conversation, output=output, workspace=workspace,
            usage=usage, deferred=deferred, checkpoint_workspace=checkpoint_workspace,
        )
        if workspace and workspace.get("provider") not in COMPUTER_PROVIDERS | {"local"}:
            raise ValueError("Unsupported workspace provider")
        checkpointing = False
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, scope.turn_id)
            session = await db.get(Session, scope.session_id)
            if turn is None or session is None:
                raise ValueError("Unknown turn.")
            saved_workspace = json.loads(session.workspace or "null")
            retained = bool(saved_workspace and saved_workspace.get("provider") in {"modal", "lambda", "docker"})
            if turn.result_fingerprint is not None:
                if turn.result_fingerprint != fingerprint:
                    raise ValueError("The completed result for this turn is immutable.")
                return bool(turn.result_accepted)
            if deferred and scope.graph is not None:
                pending = ConversationTypeAdapter.validate_json(conversation).deferred_tool_requests
                marker = f"graph-wait:{scope.graph.run_id}:{scope.graph.visit}"
                authored_wait = bool(pending and any(
                    value.get("taskonaut_graph_wait") == marker for value in pending.metadata.values()
                ))
                if authored_wait:
                    session, turn = await locked_scope(self.database, db, scope, status="running")
                    await self.database.graphs.lock_run(db, scope.graph.run_id)
                    await self.database.authorize_scope(scope, db=db)
                    await self.database.graphs.authorize(db, scope)
                    if scope.goal_generation is None:
                        from .goal_models import Goal
                        if await db.get(Goal, scope.session_id, populate_existing=True) is not None:
                            raise PermissionError("A goal was added after the wait was admitted.")
                    event = await db.scalar(select(Event).where(Event.identity == marker, Event.kind == "graph_wait"))
                    if event is None:
                        raise PermissionError("The deferred wait receipt is unavailable.")
                    state = json.loads(self.database.security.unseal(event.content))
                    from .graph_wait_deferred import require_wait_actor
                    await require_wait_actor(db, state.get("binding", {}), scope.actor_id)
                    if (state.get("deferred", {}).get("conversation") != conversation
                            or state.get("deferred", {}).get("turn_id") != turn.id
                            or state.get("resolution") or state.get("progress", {}).get("state") != "deferred"):
                        raise PermissionError("The deferred wait receipt changed before settlement.")
                    input_id = state.get("binding", {}).get("input_id")
                    if not isinstance(input_id, str) or input_id != await self.database.goals.acceptance_input_frontier(db, turn.id):
                        raise PermissionError("New guidance superseded the deferred wait.")
                    await self.database.authorize_scope(scope, input_id=input_id, db=db)
            if retained or (workspace and workspace.get("provider") in {"modal", "lambda", "docker"}):
                if not turn.preparation:
                    raise PermissionError("The retained workspace has no authorized preparation.")
                preparation = turn.preparation
                prepared = PREPARED_TURN.validate_json(self.database.security.unseal(turn.preparation))
                if (not retained or workspace != saved_workspace or prepared.workspace != saved_workspace
                        or prepared.scope.session_id != scope.session_id or prepared.scope.turn_id != scope.turn_id
                        or prepared.scope.actor_id != scope.actor_id or prepared.scope.product_grant != scope.product_grant
                        or prepared.scope.visibility != scope.visibility or prepared.scope.surface != scope.surface
                        or prepared.scope.workspace_key != scope.workspace_key):
                    raise PermissionError("The retained workspace authority changed before publication.")
                session, turn = await locked_scope(self.database, db, scope, status="running")
                if (json.loads(session.workspace or "null") != saved_workspace
                        or session.workspace_scope != scope.workspace_key
                        or turn.preparation != preparation):
                    raise PermissionError("The retained workspace authority changed before publication.")
                await require_settled(db, session.id)
            product_allowed = True
            if self.database.product_authority_enabled:
                try:
                    await self.database._check_product_turn(db, turn, scope.product_grant)
                except PermissionError:
                    product_allowed = False
                except HTTPException as error:
                    if error.status_code not in {401, 403}:
                        raise
                    product_allowed = False
            # This is the first write in the transaction. Stop fences the same
            # session row first, so whichever transaction wins decides publication.
            accepted = await db.scalar(update(Session).where(
                Session.id == scope.session_id,
                Session.active_turn == turn.id,
                Session.status == "running",
                *([Session.workspace == session.workspace, Session.workspace_scope == scope.workspace_key] if retained else []),
                literal(product_allowed),
            ).values(
                conversation=self.database.security.seal(conversation),
                workspace=json.dumps(workspace) if workspace and not retained else session.workspace,
                workspace_scope=scope.workspace_key if workspace and not retained else session.workspace_scope,
                last_actor_id=scope.actor_id, last_model=scope.model,
                last_grants=scope.grants_key,
                revision=Session.revision + 1, updated_at=now(),
                status="waiting" if deferred and not checkpointing else "saving",
            ).returning(Session.id))
            # Preserve the factual result, even when Stop won the publication race.
            turn.result = self.database.security.seal(output)
            turn.conversation = self.database.security.seal(conversation)
            turn.result_fingerprint = fingerprint
            turn.usage = json.dumps(usage)
            turn.finished_at = now()
            if accepted is None:
                turn.result_accepted = False
                return False
            turn.result_accepted = True
            turn.status = "waiting" if deferred and not checkpointing else "saving"
            completed_agents: set[str] = set()
            if scope.agent_messages:
                from .agent_messages import acknowledge_mail, receipts
                ids, completed_agents = receipts(ConversationTypeAdapter.validate_json(conversation).messages)
                # Persist consumption with the snapshot, including final-drain
                # messages whose SDK delivery event has not reached its hook.
                await acknowledge_mail(db, scope.session_id, scope.turn_id, ids)
            if deferred:
                from .questions import record_optional_deadline
                record_optional_deadline(self.database, db, turn)
                if scope.background_delegation and turn.preparation:
                    prepared = PREPARED_TURN.validate_json(self.database.security.unseal(turn.preparation))
                    prepared.scope.background_delegation = True
                    prepared.scope.background_agents = [
                        child for child in scope.background_agents if child not in completed_agents
                    ]
                    turn.preparation = self.database.security.seal(PREPARED_TURN.dump_json(prepared))
            if checkpointing:
                if turn.preparation is None or workspace is None:
                    raise ValueError("A checkpoint requires the original prepared workspace.")
                prepared = PREPARED_TURN.validate_json(self.database.security.unseal(turn.preparation))
                prepared.checkpoint_workspace = True
                prepared.checkpoint_waiting = deferred
                turn.preparation = self.database.security.seal(PREPARED_TURN.dump_json(prepared))
                session.snapshot = pending_checkpoint(scope, workspace, conversation, fingerprint)
            await db.execute(update(Turn).where(
                Turn.parent_turn == turn.id, Turn.status == "accepted"
            ).values(status="included", finished_at=now()))
            if not deferred:
                existing = await db.scalar(select(Message.id).where(Message.identity == f"answer:{turn.id}"))
                if existing is None:
                    db.add(Message(
                        session_id=session.id, turn_id=turn.id, role="assistant",
                        content=self.database.security.seal(output), identity=f"answer:{turn.id}",
                    ))
                await db.flush()
                await settle_failed_action_attempts(db, session.id, accepted_turn_id=turn.id)
            return True

    async def settle(self, turn_id: str, *, snapshot: str | None = None, warning: str | None = None) -> None:
        async with self.database._admission_session(None) as db:
            session_id = await db.scalar(select(Turn.session_id).where(Turn.id == turn_id))
            if session_id is None:
                raise ValueError("Unknown turn.")
            # Read the mutable settlement intent only after taking Stop's lock.
            # Otherwise a stale "saving" object can resurrect a stopped approval.
            await db.execute(update(Session).where(
                Session.id == session_id,
            ).values(revision=Session.revision))
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise ValueError("Unknown turn.")
            session = await db.get(Session, turn.session_id)
            if session is None or session.active_turn != turn.id or turn.status != "saving":
                return
            await self._settle_answer(db, turn, session, snapshot=snapshot, warning=warning)

    async def _settle_answer(
        self, db: AsyncSession, turn: Turn, session: Session | None, *, snapshot: str | None = None,
        warning: str | None = None, stopping: bool = False,
    ) -> None:
        """Later cleanup cannot downgrade a published answer to failure or Stop."""
        prepared = PREPARED_TURN.validate_json(
            self.database.security.unseal(turn.preparation)
        ) if turn.preparation else None
        if prepared and prepared.checkpoint_waiting:
            stopped = session is None or session.deleted or session.status == "stopped"
            turn.status = "stopped" if stopped else "waiting"
            if session is not None and session.active_turn == turn.id:
                session.save_warning = warning
                session.status = "stopped" if stopped else "waiting"
                if stopped:
                    session.active_turn = None
            return
        turn.status = "completed"
        if session is not None and session.active_turn == turn.id:
            stopped = session.deleted or session.status == "stopped"
            if snapshot and not stopped:
                session.snapshot = snapshot
            session.save_warning = warning
            # The accepted answer stays completed, but its bookkeeping cannot
            # clear a later Stop/deletion or publish a late computer image.
            session.status = "stopped" if stopped else "idle"
            session.active_turn = None
            if not stopped and not stopping:
                from .integrations.delivery_review_return import admit_repair

                await admit_repair(self.database, db, turn)

    async def fail(
        self, turn_id: str, message: str, *, only_unsettled: bool = False,
        diagnostics: dict[str, Any] | None = None, only_waiting: bool = False,
    ) -> None:
        async with self.database._admission_session(None) as db:
            # Resolve ownership without caching a mutable Turn. Stop, deletion
            # and answer publication fence the session first; take that same
            # lock before reading the outcome this failure is allowed to settle.
            session_id = await db.scalar(select(Turn.session_id).where(Turn.id == turn_id))
            if session_id is None:
                return
            locked = await db.scalar(update(Session).where(
                Session.id == session_id,
            ).values(revision=Session.revision).returning(Session.id))
            if locked is None:
                return
            turn = await db.get(Turn, turn_id)
            if turn is None:
                return
            if turn.status in ("completed", "stopped"):
                return
            if only_unsettled and turn.status not in ("starting", "running", "saving"):
                return
            session = await db.get(Session, session_id)
            if only_waiting and (turn.status != "waiting" or session is None
                                 or session.active_turn != turn.id or session.status != "waiting"):
                return
            if turn.status == "saving" and turn.result_accepted:
                await self._settle_answer(
                    db, turn, session,
                    warning="The answer was saved, but computer snapshot settlement was interrupted.",
                )
                return
            turn.status = "failed"
            turn.error = message
            turn.finished_at = now()
            from .agent_graph_evidence_session import close_evidence_children

            await close_evidence_children(db, turn.id, "failed")
            details = safe_failure_metadata(diagnostics)
            identity = f"failure-diagnostics:{turn.id}"
            if details and not await db.scalar(select(Event.id).where(Event.identity == identity)):
                db.add(Event(
                    session_id=session_id, turn_id=turn.id, kind=FAILURE_KIND, identity=identity,
                    content=self.database.security.seal(details),
                ))
            await db.flush()
            await settle_failed_action_attempts(db, session_id)
            if session and session.active_turn == turn.id:
                await self._settle_owned_graph(db, turn, "blocked")
                session.active_turn = None
                session.status = "failed"
                session.updated_at = turn.finished_at or now()

    @staticmethod
    async def _settle_owned_graph(db: AsyncSession, turn: Turn, state: Literal["blocked", "stopped"]) -> None:
        """Settle the shared run only from its owning conversation's locked current turn."""
        from .agent_graph_models import AgentGraphAdmission, AgentGraphRun

        admission = await db.get(AgentGraphAdmission, turn.id)
        if admission is None:
            return
        root = await db.get(Turn, admission.root_turn_id)
        if root is not None and root.session_id == turn.session_id:
            await db.execute(update(AgentGraphRun).where(
                AgentGraphRun.turn_id == admission.root_turn_id,
                AgentGraphRun.state == "active",
            ).values(state=state))

    async def stopped(self, turn_id: str, conversation: str | None = None) -> None:
        async with self.database._admission_session(None) as db:
            session_id = await db.scalar(select(Turn.session_id).where(Turn.id == turn_id))
            if session_id is None:
                return
            await db.execute(update(Session).where(
                Session.id == session_id,
            ).values(revision=Session.revision))
            turn = await db.get(Turn, turn_id)
            if turn is None:
                return
            session = await db.get(Session, turn.session_id)
            if session is None or session.active_turn != turn.id:
                return
            if turn.status == "saving" and turn.result_accepted:
                await self._settle_answer(
                    db, turn, session, stopping=True,
                    warning="The answer was saved before Stop interrupted computer snapshot settlement.",
                )
                return
            if conversation:
                session.conversation = self.database.security.seal(conversation)
                session.last_actor_id = turn.actor_id
                session.last_model = turn.model
                if turn.preparation:
                    prepared = PREPARED_TURN.validate_json(
                        self.database.security.unseal(turn.preparation)
                    )
                    session.last_grants = prepared.scope.grants_key
            turn.status = "stopped"
            turn.finished_at = now()
            from .agent_graph_evidence_session import close_evidence_children

            await close_evidence_children(db, turn.id, "stopped")
            await self._settle_owned_graph(db, turn, "stopped")
            session.active_turn = None
            session.status = "stopped"
            session.updated_at = turn.finished_at or now()
            # A stopped turn can never confirm its in-flight writes. Settle them
            # as failed attempts so the next task can claim the same target; a
            # late authoritative receipt may still confirm them later.
            await settle_failed_action_attempts(db, session_id)
