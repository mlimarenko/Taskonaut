"""Versioned lazy startup around the pinned SDK's native workspace lifecycle."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import replace
from typing import Any, Protocol, cast

import anyio
from pydantic import TypeAdapter
from pydantic_ai import RunContext
from pydantic_ai.agent import AbstractAgent
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering, WrapperCapability
from pydantic_ai.capabilities.abstract import WrapRunHandler
from pydantic_ai.durable_exec.temporal import TemporalDurability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import AgentStreamEvent, ToolCallPart
from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError
from pydantic_ai_harness import Coder, RepoContext, Shell
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import workflow

from .contracts import NativeToolInvocation, RunScope
from .database import Database
from .delegation import delegation_mode
from .effects import EffectReceipts
from .live_events import public_workflow_event, publish_workflow_event
from .models import Event
from .shell_recovery import RecoveringShell

COMPUTER_TOOLS = frozenset({
    "shell", "read_file", "write_file", "edit_file", "list_files", "grep",
    "save_artifact", "attachment_copy", "browser_open", "browser_read", "browser_action",
    "browser_assert", "desktop_read", "desktop_action", "credentials_run", "delegate_task", "github_checkout",
})
ProjectInstructions = Callable[[RunContext[RunScope]], Awaitable[str]]
PublishWorkspace = Callable[[RunScope, dict[str, Any]], Awaitable[None]]
RETAINED_PROVIDERS = frozenset({"modal", "lambda", "docker"})


def preparation_binding(scope: RunScope, receipt: NativeToolInvocation) -> tuple[str, dict[str, Any]]:
    identity = "graph-computer:" + hashlib.sha256(receipt.reservation_identity.encode()).hexdigest()
    return identity, {"session": scope.session_id, "turn": scope.turn_id, "actor": scope.actor_id,
                      "authority": scope.authority_id, "invocation": receipt.reservation_identity,
                      "fingerprint": receipt.fingerprint, "operation": receipt.operation}


async def read_preparation(
    database: Database, db: AsyncSession, identity: str, binding: dict[str, Any],
) -> dict[str, Any] | None:
    row = await db.scalar(select(Event).where(Event.identity == identity))
    if row is None:
        return None
    state = json.loads(database.security.unseal(row.content))
    if (row.kind != "graph_computer_prepare" or row.session_id != binding["session"]
            or row.turn_id != binding["turn"] or not isinstance(state, dict) or state.get("binding") != binding
            or not isinstance(state.get("prepared"), dict)):
        raise PermissionError("The computer preparation binding changed.")
    return state["prepared"]


def retained(ref: WorkspaceRef | None) -> bool:
    return ref is not None and ref.provider in RETAINED_PROVIDERS


class OnDemandAcquisition(WrapperCapability[RunScope]):
    async def for_run(self, ctx: RunContext[RunScope]) -> AbstractCapability[RunScope]:
        return await super().for_run(ctx)

    async def wrap_run(
        self, ctx: RunContext[RunScope], *, handler: WrapRunHandler,
    ) -> AgentRunResult[Any]:
        if retained(ctx.workspace.ref):
            return await handler()
        if ctx.workspace.ref is not None and ctx.workspace.ref.provider != "runner":
            raise WorkspaceUnavailableError("Retained computers are history and cannot execute.")
        if ctx.workspace.ref is None:
            return await handler()
        return await self.wrapped.wrap_run(ctx, handler=handler)


class OnDemandDurability(TemporalDurability[RunScope]):
    async def wrap_run(
        self, ctx: RunContext[RunScope], *, handler: WrapRunHandler,
    ) -> AgentRunResult[Any]:
        if workflow.in_workflow():
            ctx.deps.workflow_public_events = True
        return await super().wrap_run(ctx, handler=handler)

    async def wrap_run_event_stream(
        self, ctx: RunContext[RunScope], *, stream: AsyncIterable[AgentStreamEvent],
    ) -> AsyncIterable[AgentStreamEvent]:
        if not workflow.in_workflow() or not ctx.deps.workflow_public_events:
            async for event in super().wrap_run_event_stream(ctx, stream=stream):
                yield event
            return
        try:
            async for event in stream:
                if ctx.run_id == ctx.deps.root_run_id and public_workflow_event(event):
                    publish_workflow_event(event)
                # This only changes the public projection. Every original event
                # still reaches the SDK; persistence and effect receipts remain.
                yield event
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()

    def for_agent(self, agent: AbstractAgent[RunScope, Any]) -> AbstractCapability[RunScope]:
        bound = super().for_agent(agent)
        matches: list[AbstractCapability[RunScope]] = []

        def replace(capability: AbstractCapability[RunScope]) -> AbstractCapability[RunScope]:
            # 2.55.0 has no eager-acquisition option. Rewrite only its pinned
            # companion through the public capability visitor; never change
            # DurableWorkspace or its journaled first-operation acquisition.
            if (
                type(capability).__module__ == "pydantic_ai.durable_exec._workspace"
                and type(capability).__name__ == "WorkspaceEnsurer"
            ):
                matches.append(capability)
                return OnDemandAcquisition(capability)
            return capability

        result = bound.visit_and_replace(replace)
        if result is None or len(matches) != 1:
            raise TypeError("Review the pinned SDK workspace startup contract before upgrading.")
        return result


class OnDemandProjectInstructions(WrapperCapability[RunScope]):
    async def for_run(self, ctx: RunContext[RunScope]) -> AbstractCapability[RunScope]:
        return await super().for_run(ctx)

    def get_instructions(self) -> list[str | ProjectInstructions]:
        instructions = self.wrapped.get_instructions()
        if (
            not isinstance(instructions, list) or len(instructions) != 2
            or not isinstance(instructions[0], str) or not callable(instructions[1])
        ):
            raise TypeError("Review the pinned Coder project-instruction contract before upgrading.")
        project = cast(ProjectInstructions, instructions[1])

        async def when_available(ctx: RunContext[RunScope]) -> str:
            return await project(ctx) if ctx.workspace.ref is not None and not retained(ctx.workspace.ref) else ""

        return [instructions[0], when_available]



class PrepareComputer(Protocol):
    async def __call__(self, scope: RunScope, invocation: dict[str, Any], input_id: str) -> dict[str, Any]: ...


class OnDemandRepository(WrapperCapability[RunScope]):
    def __init__(
        self, wrapped: RepoContext[RunScope], publish: PublishWorkspace, *, deferred: bool = False,
        prepare: PrepareComputer | None = None,
    ) -> None:
        super().__init__(wrapped)
        self.publish = publish
        self.deferred = deferred
        self.prepare = prepare
        self.ready = False
        self.instructions = ""
        self.context_step: int | None = None
        self.lock = anyio.Lock()

    async def for_run(self, ctx: RunContext[RunScope]) -> AbstractCapability[RunScope]:
        prepared = await self.wrapped.for_run(ctx)
        if ctx.deps.graph is not None and isinstance(prepared, RepoContext) and prepared.autoload_instructions:
            # A graph node owns its instructions. Walk-up CLAUDE.md/AGENTS.md
            # discovery reads outside the file tool's retained path, so the
            # workflow-file authority would refuse the first tool call.
            prepared = replace(prepared, autoload_instructions=False)
        if ctx.workspace.ref is not None and not retained(ctx.workspace.ref):
            return prepared
        if not isinstance(prepared, RepoContext):
            raise TypeError("The pinned RepoContext no longer returns its native run capability.")
        return OnDemandRepository(prepared, self.publish, deferred=True, prepare=self.prepare)

    def get_ordering(self) -> CapabilityOrdering | None:
        # Preparation may return repository instructions without executing the
        # requested action. Do that before creating an external-effect receipt.
        return CapabilityOrdering(wraps=[EffectReceipts]) if self.deferred else self.wrapped.get_ordering()

    async def before_run(self, ctx: RunContext[RunScope]) -> None:
        if not self.deferred:
            await self.wrapped.before_run(ctx)

    async def before_tool_execute(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any],
    ) -> dict[str, Any]:
        if tool_def.name == "credentials_run":
            # Refusal needs no computer or checkout instructions.
            return args
        if tool_def.name == "delegate_task" and delegation_mode(ctx.deps) != "legacy":
            return args  # Only legacy SDK delegates share the parent's computer.
        if tool_def.name not in COMPUTER_TOOLS and not re.fullmatch(r"github_[A-Za-z0-9]{8}_checkout", tool_def.name):
            return args
        async with self.lock:
            if not self.ready:
                if (self.prepare is not None and ctx.deps.authority_id is not None
                        and ctx.deps.graph is not None):
                    # Durable host preparation publishes the exact reference the
                    # ensure gate then attaches; it never allocates twice.
                    metadata = ctx.metadata or {}
                    receipts = metadata.get("taskonaut_tool_invocations")
                    invocation = receipts.get(call.tool_call_id) if isinstance(receipts, dict) else None
                    if not isinstance(invocation, dict):
                        carried = metadata.get("taskonaut_tool_invocation")
                        if isinstance(carried, dict) and carried.get("call_id") == call.tool_call_id:
                            invocation = carried
                    if not isinstance(invocation, dict):
                        from .tool_receipts import take

                        invocation = take(str(ctx.run_id or ""), call.tool_call_id)
                    if not isinstance(invocation, dict):
                        raise ToolFailed("The selected computer tool has no retained invocation.")
                    await self.prepare(ctx.deps, invocation, ctx.deps.turn_id)
                await ctx.workspace.working_dir()
                reference = ctx.workspace.ref
                if reference is None:
                    raise RuntimeError("Computer acquisition returned no durable workspace reference.")
                await self.publish(ctx.deps, TypeAdapter(WorkspaceRef).dump_python(reference, mode="json"))
                if not isinstance(self.wrapped, RepoContext):
                    raise TypeError("The native repository context capability changed.")
                await self.wrapped.before_run(ctx)
                instructions = self.wrapped.get_instructions()
                if callable(instructions):
                    value = instructions(ctx)
                    if not isinstance(value, str) and value is not None:
                        raise TypeError("The pinned repository instructions must resolve synchronously.")
                    self.instructions = value or ""
                elif isinstance(instructions, str):
                    self.instructions = instructions
                self.context_step = ctx.run_step if self.instructions else None
                self.ready = True
        if self.context_step is not None and ctx.run_step <= self.context_step:
            raise ToolFailed(
                "The computer is ready. Review its repository instructions before choosing the next action. "
                "The requested tool did not execute.\n\n" + self.instructions
            )
        return args


def on_demand_coder(publish: PublishWorkspace, database: Database,
                    prepare: PrepareComputer | None = None) -> AbstractCapability[RunScope]:
    def replace(capability: AbstractCapability[RunScope]) -> AbstractCapability[RunScope]:
        if isinstance(capability, RepoContext):
            return OnDemandRepository(capability, publish, prepare=prepare)
        if capability.id == "coder_instructions":
            return OnDemandProjectInstructions(capability)
        if isinstance(capability, Shell):
            return RecoveringShell(capability, database)
        return capability

    result = Coder[RunScope]().visit_and_replace(replace)
    if result is None:
        raise TypeError("The native Coder capability is unavailable.")
    return result
