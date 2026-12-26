"""Pydantic workspace adapter for installation-bound runners."""
import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef, WorkspaceUnavailableError

from .contracts import RunScope
from .runner_contracts import (
    RunnerBinding,
    RunnerHealth,
    RunnerMode,
    RunnerScope,
    endpoint_key,
    read_control_token,
)
from .runner_control import ObservationError, RunnerComputer, RunnerControl
from .workspace_providers import GuestCommandBackend, GuestComputer, ProductComputer


class RunnerBackend(GuestCommandBackend):
    def __init__(
        self, settings: Any, *, scope: RunnerScope, ref: WorkspaceRef | None = None, mode: RunnerMode = "shell",
        database: Any = None, session_id: str | None = None, authority: RunScope | None = None,
        invocation_id: str | None = None,
    ):
        self.settings, self.scope, self._ref = settings, scope, ref
        self.mode: RunnerMode = mode
        self.database, self.session_id, self.authority = database, session_id, authority
        self.invocation_id = invocation_id
        self.control = RunnerControl(settings, database=database, session_id=session_id)
        self.lock = asyncio.Lock()
        self.vm: RunnerComputer | None = None

    @property
    def ref(self) -> WorkspaceRef | None:
        return self._ref

    async def _get(self) -> RunnerComputer:
        if self._ref is not None and self._ref.provider != "runner":
            raise WorkspaceUnavailableError("Retained computers are history and cannot execute")
        if self.authority is not None:
            if self.database is None:
                raise WorkspaceUnavailableError("Native runner authority is unavailable")
            await self.database.authorize_scope(self.authority)
        async with self.lock:
            if self.vm is None:
                if self._ref is None:
                    binding = await self._acquire()
                else:
                    from .runner_capacity import RunnerCapacity

                    if self.database is not None and self.session_id is not None:
                        binding = await RunnerCapacity(self.database).resolve(
                            self.session_id, self.scope, workspace_id=self._ref.id,
                            invocation_id=self.invocation_id,
                        )
                    else:
                        binding = RunnerCapacity.configured(self.settings, self.scope, self._ref.id)
                if self.invocation_id is not None:
                    binding.identity.require_scope(self.scope)
                    vm = RunnerComputer(binding, self.mode, self.settings.runner_identity_token_file)
                    try:
                        read_control_token(self.settings.runner_identity_token_file)
                    except (OSError, TypeError, ValueError) as exc:
                        raise WorkspaceUnavailableError("Runner control authentication unavailable") from exc
                    await vm.alive()
                else:
                    vm = await self.control.get(binding.workspace_id, scope=self.scope, mode=self.mode)
                if self.authority is not None:
                    if self.database is None:
                        raise WorkspaceUnavailableError("Native runner authority is unavailable")
                    await self.database.authorize_scope(self.authority)
                self.vm = vm
                self._ref = WorkspaceRef(provider="runner", id=binding.workspace_id)
            return self.vm

    async def _acquire(self) -> RunnerBinding:
        from .runner_capacity import RunnerCapacity

        if self.database is None or self.session_id is None or self.authority is None or self.mode != "shell":
            raise WorkspaceUnavailableError("Fresh prepared capacity requires an authorized native session")
        capacity = RunnerCapacity(self.database)
        modes: tuple[RunnerMode, ...] = ("shell",)
        if self.authority.graph is not None:
            async with self.database.sessions() as db:
                report = await self.database.graphs.capability_report(db, self.authority.turn_id)
            if report is None or report.runner is None or not report.runner.admissible:
                raise WorkspaceUnavailableError("The admitted runner capability is unavailable")
            modes = report.runner.modes
        binding = await capacity.resolve(self.session_id, self.scope, allocate=True, authority=self.authority,
                                         modes=modes, invocation_id=self.invocation_id)
        allocation = await capacity.allocation(self.session_id, self.scope, binding.workspace_id,
                                               invocation_id=self.invocation_id)
        if allocation is None:
            raise WorkspaceUnavailableError("The prepared slot reservation is unavailable")
        await self.database.authorize_scope(self.authority)
        seen_endpoints: set[str] = set()
        for mode in allocation.slot.supported_modes():
            url = allocation.slot.endpoint_for(mode)
            if url is None:
                continue
            key = endpoint_key(url)
            if key in seen_endpoints:
                continue
            seen_endpoints.add(key)
            assigned = await self.control.assignment(allocation.slot, allocation.reservation_id, binding,
                                                     mode=mode, observe=True)
            if not assigned:
                await self.database.authorize_scope(self.authority)
                try:
                    await self.control.assignment(allocation.slot, allocation.reservation_id, binding, mode=mode)
                except ObservationError:
                    if not await self.control.assignment(allocation.slot, allocation.reservation_id, binding,
                                                         mode=mode, observe=True):
                        raise WorkspaceUnavailableError("The reserved prepared slot has an uncertain outcome") from None
        await self.database.authorize_scope(self.authority)
        await capacity.record_preparation(allocation)
        return binding

    async def working_dir(self) -> str:
        await self._get()
        return "/workspace"

    async def _pinned_ready(self, vm: GuestComputer) -> None:
        runner = cast(RunnerComputer, vm)
        health = RunnerHealth.model_validate(await runner._post("/health", {}))
        health.require_binding(runner.binding, self.mode)
        if health.protocol != 2:
            raise WorkspaceUnavailableError("The configured runner does not support pinned commands")

    def _journal_body(self, vm: GuestComputer, body: dict[str, Any]) -> dict[str, Any]:
        runner = cast(RunnerComputer, vm)
        return {**body, "identity": runner.binding.identity.model_dump(), "mode": self.mode}

    async def _pinned_request(self, vm: GuestComputer, path: str, body: dict[str, Any],
                              authorize: Callable[[bool], Awaitable[None]]) -> dict[str, Any]:
        runner = cast(RunnerComputer, vm)
        await authorize(False)
        await self._pinned_ready(vm)
        await authorize(path == "/command")
        return await runner._post(path, self._journal_body(vm, body))


class RunnerSandbox(AbstractCapability[RunScope]):
    def __init__(self, settings: Any, database: Any = None):
        self.settings, self.database = settings, database

    def get_workspace(
        self, ctx: RunContext[RunScope], *, ref: WorkspaceRef | None, invocation_id: str | None = None,
    ) -> WorkspaceBackend | None:
        resolved_invocation = invocation_id
        if (
            resolved_invocation is None
            and ctx.deps.graph is not None
            and getattr(ctx.deps.graph, "isolated_workspace", False)
        ):
            resolved_invocation = ctx.deps.graph.invocation_id
        return RunnerBackend(
            self.settings, scope=RunnerScope(actor_id=ctx.deps.actor_id, workspace_key=ctx.deps.workspace_key), ref=ref,
            database=self.database, session_id=ctx.deps.session_id, authority=ctx.deps,
            invocation_id=resolved_invocation,
        )

    async def destroy(
        self, ref: WorkspaceRef, *, session_id: str | None = None,
        scope: RunnerScope | None = None, invocation_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        if self.database is None or session_id is None:
            raise WorkspaceUnavailableError("Prepared runners are not allocated or destroyed by sessions")
        from .runner_capacity import RunnerCapacity

        capacity = RunnerCapacity(self.database)
        async with self.database.sessions.begin() as db:
            if scope is not None:
                allocation = await capacity.allocation(
                    session_id, scope, ref.id, db=db, invocation_id=invocation_id,
                )
                if allocation is None or allocation.binding.workspace_id != ref.id:
                    raise WorkspaceUnavailableError("Prepared runner reservation not found for workspace")
            released = await capacity.release(
                db, session_id, invocation_id=invocation_id, turn_id=turn_id,
            )
        if not released:
            raise WorkspaceUnavailableError("Prepared runner reservation could not be released")


class RunnerProductComputer(ProductComputer):
    provider = "runner"
    backend: RunnerBackend

    def __init__(self, settings: Any, identity: str, *, scope: RunnerScope, mode: RunnerMode = "shell",
                 database: Any = None, session_id: str | None = None):
        super().__init__(RunnerBackend(
            settings, scope=scope, ref=WorkspaceRef(provider="runner", id=identity), mode=mode,
            database=database, session_id=session_id,
        ), identity)
