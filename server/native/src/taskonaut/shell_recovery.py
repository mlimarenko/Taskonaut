"""Check command readiness inside the native shell activity, before dispatch.

A dead computer is not evidence that an earlier command did not execute. The
activity that owns the pre-dispatch claim records the exact identity its command
dispatches under, so a repeated delivery observes the runner journal by that
identity instead of sending the command again.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from functools import cached_property
from typing import Any

import anyio
from fastapi import HTTPException
from pydantic_ai import RunContext
from pydantic_ai.capabilities import WrapperCapability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset, ToolsetTool
from pydantic_ai.workspaces import WorkspaceError, WorkspaceReadOnlyError, WorkspaceUnavailableError
from pydantic_ai_harness.shell import Shell, ShellToolset
from sqlalchemy import update

from . import execution_budget
from .contracts import RunScope
from .database import Database
from .effects import SHELL_READINESS_SUPPORTED, SHELL_RECOVERY_VERSION, effect_id
from .models import Effect, new_id, now
from .runner_control import ObservationError, UnknownCommand
from .workspace_providers import dispatch_claim

UNAVAILABLE = (
    "The command did not run: this conversation's computer is no longer available. "
    "Taskonaut verified this before command dispatch; no outcome review is needed. "
    "Do not retry commands on this computer. Continue with connected read tools where "
    "possible and explain any unavailable local work. Do not replace it with an empty "
    "computer or claim that unsaved files were recovered."
)
NOT_READY = (
    "The command did not run: the computer could not be reached after two readiness checks. "
    "No outcome review is needed. Use other available tools or explain the connection problem."
)
UNCERTAIN = (
    "This shell call already has an execution claim. Its outcome cannot be inferred "
    "from computer availability. Do not repeat it."
)
NOT_DISPATCHED = (
    "The command did not run: the runner journal has no record of this dispatch. "
    "A new call would be a new launch."
)
LAUNCH_FAILED = (
    "The command did not run: the runner journal recorded its launcher exiting with code {exit_code} "
    "before the command started. Launcher output:\n{output}"
)
STARTED_UNKNOWN = (
    "The command was started, but its result was lost before delivery and its outcome is unknown. "
    "The runner journal only confirms the launch; it carries neither the command's exit status nor "
    "its output, so do not read it as the command's result. Do not repeat it. Inspect the workspace "
    "or the job's status files with read tools to learn what happened."
)
MIN_SHELL_SECONDS = 1.0
"""Shortest foreground wait still worth asking the shell for."""
ACTIVITY_EXIT_RESERVE_SECONDS = 2.0
"""Time kept after the wait to hand back handles before the activity deadline."""
LAUNCHER_OUTPUT_CHARS = 4000
logger = logging.getLogger(__name__)


class RecoveringShell(WrapperCapability[RunScope]):
    def __init__(self, shell: Shell[RunScope], database: Database):
        super().__init__(shell)
        self.database = database
        self.default_timeout = shell.default_timeout

    @cached_property
    def registered_toolset(self) -> FunctionToolset[RunScope]:
        native = self.wrapped.get_toolset()
        if not isinstance(native, ShellToolset) or set(native.tools) != {"shell"}:
            raise TypeError("Review the pinned Coder shell contract before upgrading.")
        return ReadyShellToolset(native, self.database, default_timeout=self.default_timeout)

    def get_toolset(self) -> FunctionToolset[RunScope]:
        return self.registered_toolset


class ReadyShellToolset(FunctionToolset[RunScope]):
    def __init__(self, native: ShellToolset[RunScope], database: Database,
                 default_timeout: float | None = None):
        # Keep the SDK's schemas, validation, activity ID and output limits.
        super().__init__(tools=list(native.tools.values()), id=native.id)
        self.native = native
        self.database = database
        self.default_timeout = (
            default_timeout if default_timeout is not None else getattr(native, "_default_timeout", None)
        )

    @staticmethod
    def project_definition(definition: ToolDefinition) -> ToolDefinition:
        return replace(
            definition, metadata={**(definition.metadata or {}), SHELL_READINESS_SUPPORTED: True},
        )

    async def get_tools(self, ctx: RunContext[RunScope]) -> dict[str, ToolsetTool[RunScope]]:
        return {
            name: replace(tool, tool_def=self.project_definition(tool.tool_def))
            for name, tool in (await self.native.get_tools(ctx)).items()
        }

    async def transition(
        self, ctx: RunContext[RunScope], identity: str, expected: dict[str, Any],
        replacement: dict[str, Any], *, settled: str | None = None,
    ) -> bool:
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            if (
                row is None or row.session_id != ctx.deps.session_id
                or row.turn_id != ctx.deps.turn_id or row.actor_id != ctx.deps.actor_id
                or row.tool_name != "shell" or row.state != "pending" or not row.resolution
                or json.loads(self.database.security.unseal(row.resolution)) != expected
            ):
                return False
            values: dict[str, Any] = {"resolution": self.database.security.seal(replacement)}
            if settled is not None:
                values.update(state=settled, settled_at=now())
            changed = await db.scalar(update(Effect).where(
                Effect.id == identity, Effect.state == "pending", Effect.resolution == row.resolution,
            ).values(**values).returning(Effect.id))
            return changed is not None

    async def receipt(self, ctx: RunContext[RunScope], identity: str) -> dict[str, Any] | None:
        async with self.database.sessions() as db:
            row = await db.get(Effect, identity)
            if (
                row is None or row.session_id != ctx.deps.session_id or row.turn_id != ctx.deps.turn_id
                or row.actor_id != ctx.deps.actor_id or row.tool_name != "shell" or not row.resolution
            ):
                return None
            value = json.loads(self.database.security.unseal(row.resolution))
            return value if isinstance(value, dict) else None

    async def readiness(self, ctx: RunContext[RunScope]) -> None:
        for attempt in range(2):
            try:
                await self.database.authorize_scope(ctx.deps)
                async with asyncio.timeout(15):
                    await ctx.workspace.working_dir()
                return
            except WorkspaceUnavailableError as error:
                raise ToolFailed(UNAVAILABLE) from error
            except (WorkspaceReadOnlyError, PermissionError, HTTPException) as error:
                raise ToolFailed(
                    "The command did not run: computer access was refused before dispatch. "
                    "No outcome review is needed."
                ) from error
            except (WorkspaceError, TimeoutError, OSError) as error:
                if attempt:
                    raise ToolFailed(NOT_READY) from error

    def bounded_arguments(self, args: dict[str, Any]) -> dict[str, Any]:
        """Keep the shell wait inside what is left of the attempt."""
        remaining = execution_budget.remaining()
        if remaining is None:
            return args
        limit = max(MIN_SHELL_SECONDS, remaining - ACTIVITY_EXIT_RESERVE_SECONDS)
        requested = args.get("timeout")
        effective = self.default_timeout if requested is None else requested
        if effective is not None and effective <= limit:
            return args
        return {**args, "timeout": limit}

    async def record_dispatch(
        self, ctx: RunContext[RunScope], command_id: str, request: dict[str, Any], fingerprint: str,
        identity: str,
    ) -> None:
        """Persist the complete dispatch identity in one step, before the command can run."""
        if not await self.transition(ctx, identity, {"shell_phase": "dispatching"}, {
            "shell_phase": "dispatched", "command_id": command_id,
            "request": request, "journal_fingerprint": fingerprint,
        }):
            # Without the original identity the journal cannot be observed later.
            raise ToolFailed(UNCERTAIN)

    async def settle(
        self, ctx: RunContext[RunScope], identity: str, expected: dict[str, Any],
        resolution: dict[str, Any], state: str,
    ) -> None:
        phase = "settled" if state == "confirmed" else state
        if not await self.transition(
            ctx, identity, expected, {**resolution, "shell_phase": phase}, settled=state,
        ):
            raise ToolFailed(UNCERTAIN)

    async def observe(
        self, ctx: RunContext[RunScope], request: dict[str, Any], fingerprint: str,
    ) -> dict[str, Any]:
        """Read the original launch journal; it is never sent a second time."""
        pinned = getattr(getattr(ctx.workspace, "backend", None), "pinned", None)
        if pinned is None:
            raise ObservationError("The workspace cannot observe the original command")

        async def authorize(_: bool) -> None:
            await self.database.authorize_scope(ctx.deps)

        remaining = execution_budget.remaining()
        observe_for = None if remaining is None else max(0.0, remaining - ACTIVITY_EXIT_RESERVE_SECONDS)
        return await pinned(request, fingerprint, dispatch=False, authorize=authorize,
                            observe_for=observe_for)

    async def recover(self, ctx: RunContext[RunScope], identity: str) -> Any:
        """Resolve a delivery that is not this attempt's own pre-dispatch claim.

        Only the launcher is journaled. A settled launcher records whether the
        command was started: the wrapper refuses to run it when its launcher
        dies first, and a zero exit means it published `launch.ready`.
        """
        receipt = await self.receipt(ctx, identity)
        if (
            receipt is None or receipt.get("shell_phase") != "dispatched"
            or not receipt.get("command_id") or not isinstance(receipt.get("request"), dict)
            or not receipt.get("journal_fingerprint")
        ):
            # A legacy receipt names no command, so no journal may be trusted and nothing is sent.
            raise ToolFailed(UNCERTAIN)
        try:
            result = await self.observe(ctx, receipt["request"], receipt["journal_fingerprint"])
        except UnknownCommand:
            await self.settle(
                ctx, identity, receipt, {"command_id": receipt["command_id"]}, "not_dispatched",
            )
            raise ToolFailed(NOT_DISPATCHED) from None
        except (ObservationError, OSError, WorkspaceUnavailableError):
            # The journal has not settled: the command may still be starting.
            raise ToolFailed(UNCERTAIN) from None
        if result["exit_code"] != 0:
            await self.settle(
                ctx, identity, receipt, {**receipt, "result": result}, "not_dispatched",
            )
            output = (result["stdout"] + result["stderr"])[-LAUNCHER_OUTPUT_CHARS:] or "(no output)"
            raise ToolFailed(LAUNCH_FAILED.format(exit_code=result["exit_code"], output=output))
        await self.settle(ctx, identity, receipt, {**receipt, "result": result}, "confirmed")
        raise ToolFailed(STARTED_UNKNOWN)

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[RunScope],
        tool: ToolsetTool[RunScope],
    ) -> Any:
        if not (tool.tool_def.metadata or {}).get(SHELL_RECOVERY_VERSION):
            return await self.native.call_tool(name, tool_args, ctx, tool)
        identity = effect_id(ctx, ToolCallPart(name, tool_args, tool_call_id=ctx.tool_call_id or ""))
        claim = {"shell_phase": "checking", "claim": new_id()}
        if not await self.transition(ctx, identity, {"shell_phase": "reserved"}, claim):
            return await self.recover(ctx, identity)
        try:
            await self.readiness(ctx)
            # Stop or steering during the read check cannot authorize dispatch.
            await self.database.authorize_scope(ctx.deps)
        except BaseException:
            # No user command was dispatched, including when the check was cancelled.
            # Retain the original failure if receipt persistence itself is unavailable.
            try:
                with anyio.CancelScope(shield=True):
                    await self.transition(
                        ctx, identity, claim, {"shell_phase": "not_dispatched"},
                        settled="not_dispatched",
                    )
            except Exception:  # noqa: BLE001 - preserve the original failure and the pending receipt
                logger.warning("Could not persist the shell's pre-dispatch refusal; its receipt remains pending.")
            raise
        command_id = identity[:32]
        dispatching = {"shell_phase": "dispatching"}
        if not await self.transition(ctx, identity, claim, dispatching):
            raise ToolFailed(UNCERTAIN)

        async def before_dispatch(request: dict[str, Any], fingerprint: str) -> None:
            await self.record_dispatch(ctx, command_id, request, fingerprint, identity)

        try:
            async with dispatch_claim(command_id, before_dispatch):
                return await self.native.call_tool(name, self.bounded_arguments(tool_args), ctx, tool)
        except BaseException:
            # Only a command that never reached the identity claim is provably unsent.
            try:
                with anyio.CancelScope(shield=True):
                    await self.transition(
                        ctx, identity, dispatching, {"shell_phase": "not_dispatched"},
                        settled="not_dispatched",
                    )
            except Exception:  # noqa: BLE001 - preserve the failure; a dispatched receipt stays pending
                logger.warning("Could not persist the shell's pre-dispatch failure; its receipt remains pending.")
            raise
