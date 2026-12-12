"""Fence possibly completed external writes without replacing the SDK's tool ledger."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, replace
from typing import Any

from app.infrastructure_connections import INFRASTRUCTURE_WRITE_OPERATIONS
from app.mcp_tools import MCP_OPERATIONS, MCPToolArgs
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, durable_operation
from pydantic_ai.capabilities.abstract import WrapToolExecuteHandler
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart, ToolReturn
from pydantic_ai.tools import ToolDefinition
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

from .browser_outcomes import BROWSER_OUTCOME, BROWSER_WRITES, BrowserNotDispatched, BrowserOutcomeUnknown
from .connection_policy import read_only_tool
from .connections import canonical_connection_operation
from .connector_effects import OPERATIONS, ConnectorBinding, ConnectorEvidence, load_evidence
from .contracts import RunScope
from .database import Database
from .effect_gate import workflow_effect_lock
from .input_identity import input_identity
from .models import Effect, User, now
from .pr_publications import CreationReceipt, creation_receipt, persist_publication

logger = logging.getLogger(__name__)

COMPUTER_EFFECTS = {"shell", "run_command", "start_command", "credentials_run"}
SKILL_EFFECTS = {"skill_create", "skill_update", "skill_delete"}
AUTOMATION_EFFECTS = {
    "automation_create", "automation_update", "automation_migrate",
    "automation_enable", "automation_pause", "automation_retire",
    "automation_grant", "automation_self_update", "automation_claim_item",
    "automation_webhook_setup",
}
SCOPED_AUTOMATION_EFFECTS = {
    "automation_grant", "automation_self_update", "automation_claim_item", "automation_webhook_setup",
}
SERVICE_PREFIXES = ("github_", "linear_", "notion_", "slack_", "gitlab_", "youtrack_", "piping_")
SHELL_RECOVERY_VERSION = "taskonaut-shell-readiness-v1"
SHELL_READINESS_SUPPORTED = "taskonaut_shell_readiness_supported"


class PendingEffectError(PermissionError):
    """A new call was refused before dispatch; the earlier receipt stays pending."""


def requires_receipt(tool: ToolDefinition) -> bool:
    binding = (tool.metadata or {}).get("taskonaut_connection")
    if isinstance(binding, dict) and binding.get("operation") in OPERATIONS:
        return True
    if (
        tool.name in SKILL_EFFECTS or tool.name == "credentials_run"
        or tool.name in SCOPED_AUTOMATION_EFFECTS or tool.name in BROWSER_WRITES
    ):
        return True
    return tool.name in COMPUTER_EFFECTS | AUTOMATION_EFFECTS or (
        tool.name.startswith(SERVICE_PREFIXES) and not read_only_tool(tool)
    )


def effect_id(ctx: RunContext[RunScope], call: ToolCallPart) -> str:
    return hashlib.sha256(f"{ctx.deps.turn_id}:{ctx.run_id}:{call.tool_call_id}".encode()).hexdigest()


def browser_phase(database: Database, row: Effect) -> str | None:
    if not row.resolution:
        return None
    value = json.loads(database.security.unseal(row.resolution))
    return value.get("browser_phase") if isinstance(value, dict) else None


async def claim_browser_dispatch(database: Database, scope: RunScope, identity: str, name: str) -> None:
    """Claim one guest attempt inside the tool activity, including redelivery.

    Workflow-side reservation alone cannot fence a repeated activity delivery.
    A committed dispatch marker is never reset automatically, even if its worker
    dies before it can send the command.
    """
    await database.authorize_scope(scope)
    async with database.sessions.begin() as db:
        row = await db.get(Effect, identity)
        if row is None:
            raise BrowserNotDispatched("This browser call has no durable reservation. It did not execute.")
        if (
            row.session_id != scope.session_id or row.turn_id != scope.turn_id
            or row.actor_id != scope.actor_id or row.tool_name != name or name not in BROWSER_WRITES
        ):
            raise BrowserNotDispatched("This browser call does not own its durable reservation.")
        if row.state != "pending" or browser_phase(database, row) != "reserved":
            raise BrowserOutcomeUnknown("This browser call was already dispatched or settled. It will not be repeated.")
        claimed = await db.scalar(update(Effect).where(
            Effect.id == identity, Effect.state == "pending", Effect.resolution == row.resolution,
        ).values(resolution=database.security.seal({"browser_phase": "dispatched"})).returning(Effect.id))
        if claimed is None:
            raise BrowserOutcomeUnknown("Another worker already claimed this browser call. It will not be repeated.")


async def confirm_effect(database: Database, identity: str, *, factual_receipt: bool = True) -> None:
    """Persist received evidence without making another provider call."""
    async with database.sessions.begin() as db:
        statement = update(Effect).where(
            # A late authoritative receipt can still confirm the original
            # attempt after its turn failed; this never dispatches it again.
            Effect.id == identity, Effect.state.in_(("pending", "failed")),
        )
        if not factual_receipt:
            # Historical generic acknowledgements are not completion evidence
            # for credential commands, even when an old activity starts later.
            statement = statement.where(Effect.tool_name != "credentials_run")
        await db.execute(statement.values(state="confirmed", settled_at=now()))


async def refuse_credential_command(database: Database, scope: RunScope, identity: str) -> str:
    """Record only an owned, unclaimed refusal; preserve every uncertain outcome."""
    async with database.sessions.begin() as db:
        changed = await db.scalar(update(Effect).where(
            Effect.id == identity, Effect.session_id == scope.session_id,
            Effect.turn_id == scope.turn_id, Effect.actor_id == scope.actor_id,
            Effect.tool_name == "credentials_run", Effect.state == "pending", Effect.resolution.is_(None),
        ).values(state="not_dispatched", settled_at=now()).returning(Effect.id))
        if changed:
            return "not_dispatched"
        row = await db.get(Effect, identity)
        if (row is not None and row.session_id == scope.session_id and row.turn_id == scope.turn_id
                and row.actor_id == scope.actor_id and row.tool_name == "credentials_run"):
            if row.state == "not_dispatched":
                return "not_dispatched"
            if row.state == "confirmed":
                return "confirmed"
        return "unknown"


class EffectReceipts(AbstractCapability[RunScope]):
    id = "taskonaut_effects"

    def __init__(self, database: Database):
        self.database = database

    @durable_operation("reserve")
    async def reserve(
        self, scope: RunScope, identity: str, name: str, args: dict[str, Any],
        shell_readiness: bool = False,
        connector: ConnectorBinding | None = None,
    ) -> None:
        await self.database.authorize_scope(scope)
        if connector is not None and connector.operation in MCP_OPERATIONS.values():
            args = MCPToolArgs.model_validate(args).model_dump(exclude_unset=True, mode="json")
        serialized = json.dumps(args, sort_keys=True, default=str)
        fingerprint = hashlib.sha256(f"{name}:{serialized}".encode()).hexdigest()
        retained_arguments = serialized
        if connector is not None and connector.operation == "gitlab_api_write":
            from app.gitlab import redacted_evidence

            # Keep the actual-call hash, but never expose credential/variable values
            # through the action inventory or retained connector evidence.
            retained_arguments = json.dumps(redacted_evidence(args), sort_keys=True, default=str)
        elif connector is not None and connector.operation in INFRASTRUCTURE_WRITE_OPERATIONS:
            from app.infrastructure_connections import redacted_input

            # Infrastructure writes carry file contents, request bodies and patches;
            # retain the exact target identity and hashes only.
            retained_arguments = json.dumps(
                redacted_input(connector.operation, args), sort_keys=True, default=str,
            )
        try:
            async with self.database.sessions.begin() as db:
                previous = await db.get(Effect, identity)
                if previous:
                    if previous.fingerprint != fingerprint:
                        raise ValueError("An effect identity cannot change its operation.")
                    return
                if await db.scalar(select(Effect.id).where(
                    Effect.session_id == scope.session_id, Effect.state == "pending"
                )):
                    raise PendingEffectError("An earlier action needs reconciliation before another write.")
                actor = await db.get(User, scope.actor_id) if connector is not None else None
                connector_resolution = ConnectorEvidence(
                    binding=connector, requester_auth_version=actor.auth_version, requester_role=actor.role,
                ).model_dump_json() if connector is not None and actor is not None else None
                db.add(Effect(
                    id=identity, session_id=scope.session_id, turn_id=scope.turn_id,
                    actor_id=scope.actor_id, tool_name=name,
                    arguments=self.database.security.seal(retained_arguments), fingerprint=fingerprint,
                    resolution=(
                        self.database.security.seal(connector_resolution)
                        if connector_resolution is not None else
                        self.database.security.seal({"browser_phase": "reserved"})
                        if name in BROWSER_WRITES else
                        self.database.security.seal({"shell_phase": "reserved"})
                        if name == "shell" and shell_readiness else None
                    ),
                ))
        except IntegrityError as error:
            raise PendingEffectError("Another action is awaiting a confirmed outcome.") from error

    @durable_operation("confirm")
    async def confirm(self, identity: str) -> None:
        # Credential completion was committed by the old tool itself, not this acknowledgement.
        await confirm_effect(self.database, identity, factual_receipt=False)

    @durable_operation("credential_refusal")
    async def credential_refusal(self, scope: RunScope, identity: str) -> str:
        return await refuse_credential_command(self.database, scope, identity)

    @durable_operation("browser_state")
    async def browser_state(self, identity: str) -> str | None:
        """Read already-admitted evidence even after Stop or access revocation."""
        async with self.database.sessions() as db:
            row = await db.get(Effect, identity)
            return row.state if row is not None and row.tool_name in BROWSER_WRITES else None

    @durable_operation("connector_state")
    async def connector_state(self, identity: str) -> str:
        async with self.database.sessions() as db:
            row = await db.get(Effect, identity)
            if row is None:
                return "unknown"
            value = load_evidence(self.database, row)
            return value.observations[-1].outcome if value.observations else "unknown"

    @durable_operation("not_dispatched")
    async def not_dispatched(self, identity: str) -> bool:
        """Settle a trusted refusal without clearing an earlier unknown attempt."""
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            if row is None or row.tool_name not in BROWSER_WRITES:
                return False
            if row.state == "not_dispatched":
                return True
            if row.state != "pending" or browser_phase(self.database, row) != "reserved":
                return False
            matched = await db.scalar(update(Effect).where(
                Effect.id == identity, Effect.state == "pending", Effect.resolution == row.resolution,
            ).values(state="not_dispatched", settled_at=now()).returning(Effect.id))
            return matched is not None

    @durable_operation("record_pr_publication")
    async def record_pr_publication(self, scope: RunScope, identity: str, receipt: dict[str, Any]) -> None:
        await persist_publication(self.database, scope, identity, CreationReceipt(**receipt))

    @staticmethod
    def project_definition(
        definition: ToolDefinition, *, receipt_required: bool, shell_recovery_enabled: bool,
    ) -> ToolDefinition:
        if (definition.name == "shell" and (definition.metadata or {}).get(SHELL_READINESS_SUPPORTED)
                and shell_recovery_enabled):
            return replace(
                definition, sequential=True,
                metadata={**(definition.metadata or {}), SHELL_RECOVERY_VERSION: True},
            )
        return replace(definition, sequential=True) if receipt_required else definition

    async def prepare_tools(
        self, ctx: RunContext[RunScope], tool_defs: list[ToolDefinition]
    ) -> list[ToolDefinition]:
        prepared = []
        for tool in tool_defs:
            shell_enabled = bool(
                tool.name == "shell" and (tool.metadata or {}).get(SHELL_READINESS_SUPPORTED)
            )
            # Shell readiness owns its own receipt path; the generic receipt
            # project does not add a second one.
            receipt = False if shell_enabled else requires_receipt(tool)
            prepared.append(self.project_definition(
                tool, receipt_required=receipt, shell_recovery_enabled=shell_enabled,
            ))
        return prepared

    async def wrap_tool_execute(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any], handler: WrapToolExecuteHandler,
    ) -> Any:
        if not workflow.in_workflow() or not requires_receipt(tool_def):
            return await handler(args)
        # The SDK handler includes reservation, dispatch and confirmation. Only
        # guarded effects wait here: models, reads and delegate_task stay parallel.
        # Cancelling a waiter creates no receipt. Cancelling an in-flight effect
        # leaves its existing uncertainty fence intact, never authorizing replay.
        async with workflow_effect_lock(ctx.deps.session_id):
            return await handler(args)

    async def before_tool_execute(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any],
    ) -> dict[str, Any]:
        if requires_receipt(tool_def):
            # A deferred native tool has not dispatched yet. ApprovalRequired is
            # enforced by the SDK before this hook once the tool is marked below.
            identity = effect_id(ctx, call)
            try:
                if tool_def.name == "shell" and (tool_def.metadata or {}).get(SHELL_RECOVERY_VERSION):
                    await self.reserve(ctx.deps, identity, call.tool_name, args, shell_readiness=True)
                elif (tool_def.metadata or {}).get("taskonaut_connection", {}).get("operation") in OPERATIONS:
                    selected = canonical_connection_operation(ctx.deps, call.tool_name, tool_def)
                    assert selected is not None
                    operation, grant_id = selected
                    await self.reserve(ctx.deps, identity, call.tool_name, args, connector=ConnectorBinding(
                        scope=ctx.deps, operation=operation, grant_id=grant_id, run_id=str(ctx.run_id),
                        call_id=call.tool_call_id,
                        input_id=(ctx.metadata or {}).get("taskonaut_input_id") or input_identity(ctx),
                    ))
                else:
                    await self.reserve(ctx.deps, identity, call.tool_name, args)
            except Exception as error:
                cause = error.cause if isinstance(error, ActivityError) else error
                if isinstance(cause, PendingEffectError) or (
                    isinstance(cause, ApplicationError) and cause.type == "PendingEffectError"
                ):
                    raise ToolFailed(
                        "This action did not run. An earlier action has an unconfirmed outcome. "
                        "Use available read tools to inspect it, then report the failure and end this turn. "
                        "Do not repeat the earlier action. The user can send another message to continue."
                    ) from error
                if tool_def.name in BROWSER_WRITES and await self.not_dispatched(identity):
                    raise ToolFailed("Browser reservation failed before dispatch. The action did not execute.") from error
                raise
        return args

    async def after_tool_execute(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any], result: Any,
    ) -> Any:
        if (tool_def.metadata or {}).get("taskonaut_connection", {}).get("operation") in OPERATIONS:
            outcome = await self.connector_state(effect_id(ctx, call))
            if outcome != "confirmed":
                raise ToolFailed(f"Connector outcome is {outcome}. The original call will never be resent.")
            return result
        if tool_def.name in BROWSER_WRITES:
            surface = "desktop" if tool_def.name == "desktop_action" else "browser"
            outcome = (result.metadata or {}).get(BROWSER_OUTCOME) if isinstance(result, ToolReturn) else None
            if outcome in {"not_dispatched", "unknown"}:
                guarded = requires_receipt(tool_def)
                identity = effect_id(ctx, call)
                if not guarded and outcome == "not_dispatched":
                    raise ToolFailed(str(result.return_value))
                if guarded and outcome == "not_dispatched" and await self.not_dispatched(identity):
                    raise ToolFailed(str(result.return_value))
                state = await self.browser_state(identity) if guarded else None
                if state == "confirmed":
                    raise ToolFailed(f"The {surface} action completed, but its result could not be delivered. Do not repeat it.")
                if state == "not_dispatched":
                    raise ToolFailed(f"This {surface} call was already refused before dispatch. It was not repeated.")
                raise ToolFailed(
                    f"The {surface} outcome is uncertain. Use {surface}_read to inspect it and report "
                    "the failed attempt. Do not repeat the action automatically or ask the user to verify its outcome."
                )
            if requires_receipt(tool_def) and outcome != "completed":
                # A missing/malformed result marker cannot attest success.
                raise ToolFailed(
                    f"The {surface} result has no confirmed outcome. Inspect it and report the failed attempt. "
                    "Do not repeat the action automatically."
                )
        if requires_receipt(tool_def):
            await self.confirm(effect_id(ctx, call))
            is_creation = call.tool_name.startswith("github_") and call.tool_name.endswith(
                ("_create_pull_request", "_open_pull_request")
            )
            if is_creation:
                try:
                    receipt = creation_receipt(
                        ctx.deps, call.tool_name, args, result,
                        workflow.now().isoformat() if workflow.in_workflow() else now(),
                    )
                    if receipt:
                        await self.record_pr_publication(ctx.deps, effect_id(ctx, call), asdict(receipt))
                except Exception:  # noqa: BLE001
                    # This projection cannot turn a confirmed write into a
                    # failed tool or invite repetition of the GitHub write.
                    logger.warning("Confirmed PR analytics receipt was not saved; coverage is incomplete.")
        return result

    async def on_tool_execute_error(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any], error: Exception,
    ) -> Any:
        cause = error.cause if isinstance(error, ActivityError) else None
        if (
            tool_def.name == "credentials_run" and requires_receipt(tool_def)
            and isinstance(cause, ApplicationError)
            and cause.type in {"TaskonautGuidanceChanged", "TaskonautPermissionDenied", "TaskonautMissingExecutionScope"}
        ):
            outcome = await self.credential_refusal(ctx.deps, effect_id(ctx, call))
            if outcome == "not_dispatched":
                raise ToolFailed("Credential execution was refused before dispatch. Do not repeat it.") from error
            if outcome == "confirmed":
                raise ToolFailed("This credential command was already confirmed. Do not repeat it.") from error
            raise ToolFailed("The credential command outcome is unknown. Do not repeat it.") from error
        if tool_def.name in BROWSER_WRITES and requires_receipt(tool_def):
            surface = "desktop" if tool_def.name == "desktop_action" else "browser"
            identity = effect_id(ctx, call)
            if isinstance(cause, ApplicationError) and cause.type in {
                "TaskonautGuidanceChanged", "TaskonautPermissionDenied", "TaskonautMissingExecutionScope",
            } and await self.not_dispatched(identity):
                raise ToolFailed("Execution authority changed before browser dispatch. The action did not execute.") from error
            state = await self.browser_state(identity)
            if state == "confirmed":
                raise ToolFailed(f"The {surface} action completed, but its result could not be delivered. Do not repeat it.") from error
            if state == "not_dispatched":
                raise ToolFailed(f"This {surface} call was already refused before dispatch. It was not repeated.") from error
            raise ToolFailed(
                f"The {surface} outcome is uncertain. Inspect with {surface}_read and report the failed attempt. "
                "Do not repeat the action automatically or ask the user to verify its outcome."
            ) from error
        if (
            requires_receipt(tool_def) and isinstance(cause, ApplicationError)
            and cause.type in {"TaskonautGuidanceChanged", "TaskonautPermissionDenied", "TaskonautMissingExecutionScope"}
            and not tool_def.name.startswith(("gitlab_", "youtrack_"))
        ):
            # Our inbound interceptor refused before calling the tool body. This
            # outcome is known, so it must not leave a false uncertainty barrier.
            await self.confirm(effect_id(ctx, call))
        raise error
