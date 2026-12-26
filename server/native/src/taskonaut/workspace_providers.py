"""Exhaustive workspace selection; persisted references never change providers."""
import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol
from uuid import uuid4

import httpx
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.workspaces import (
    CommandResult,
    SupportsCommands,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from pydantic_ai.workspaces.protocol import validate_timeout

from .contracts import RunScope
from .runner_control import ObservationError
from .settings import Settings

logger = logging.getLogger(__name__)
COMPUTER_PROVIDERS = frozenset({"modal", "lambda", "docker", "runner"})
FILE_CHUNK_BYTES = 64 * 1024  # Base64 must remain below Linux's per-argument limit.
MAX_OUTPUT_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class DispatchClaim:
    """The durable identity the first command of one shell call must dispatch under."""

    command_id: str
    before_dispatch: Callable[[dict[str, Any], str], Awaitable[None]]


_DISPATCH: ContextVar[DispatchClaim | None] = ContextVar("taskonaut_command_dispatch", default=None)


@asynccontextmanager
async def dispatch_claim(
    command_id: str, before_dispatch: Callable[[dict[str, Any], str], Awaitable[None]],
) -> AsyncGenerator[None]:
    """Bind the call's identity to its first command; later reads and signals stay plain."""
    with _DISPATCH.set(DispatchClaim(command_id, before_dispatch)):
        yield


class ProductComputer:
    """Product file/Git preparation uses the same workspace command backend."""
    def __init__(self, backend: SupportsCommands, identity: str):
        self.object_id, self.backend = identity, backend
        self.exec = SimpleNamespace(aio=self.execute)
        self.filesystem = SimpleNamespace(
            write_bytes=SimpleNamespace(aio=self.write_bytes),
            copy_from_local=SimpleNamespace(aio=self.copy_from_local),
        )

    async def execute(self, *command: str, timeout: float | None = None) -> Any:
        result = await self.backend.run(command, timeout=timeout)
        async def wait():
            return result.exit_code
        async def stdout():
            return result.stdout
        async def stderr():
            return result.stderr
        return SimpleNamespace(
            returncode=result.exit_code, wait=SimpleNamespace(aio=wait),
            stdout=SimpleNamespace(read=SimpleNamespace(aio=stdout)),
            stderr=SimpleNamespace(read=SimpleNamespace(aio=stderr)),
        )

    async def _write(self, path: str, raw: bytes, *, append: bool) -> None:
        result = await self.backend.run([
            "python3", "-I", "-c",
            ("import base64,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True,exist_ok=True); "
             "p.open(sys.argv[2]).write(base64.b64decode(sys.argv[3]))"),
            path, "ab" if append else "wb", base64.b64encode(raw).decode(),
        ], timeout=30)
        if result.exit_code:
            raise RuntimeError("Native workspace file transfer failed")

    async def write_bytes(self, raw: bytes, path: str) -> None:
        for offset in range(0, max(1, len(raw)), FILE_CHUNK_BYTES):
            await self._write(path, raw[offset:offset + FILE_CHUNK_BYTES], append=offset > 0)

    async def copy_from_local(self, source: Path, destination: str) -> None:
        with source.open("rb") as stream:
            append = False
            while chunk := stream.read(FILE_CHUNK_BYTES):
                await self._write(destination, chunk, append=append)
                append = True
            if not append:
                await self._write(destination, b"", append=False)


class GuestComputer(Protocol):
    lock: asyncio.Lock
    async def request(self, path: str, body: dict[str, Any]) -> dict: ...
    async def alive(self) -> bool: ...


class GuestCommandBackend:
    """One command protocol for isolated guests, independent of their host provider."""

    async def _get(self) -> GuestComputer:
        raise NotImplementedError

    async def _pinned_ready(self, vm: GuestComputer) -> None:
        raise WorkspaceUnavailableError("This workspace does not support pinned commands")

    async def _pinned_request(self, vm: GuestComputer, path: str, body: dict[str, Any],
                              authorize: Callable[[bool], Awaitable[None]]) -> dict[str, Any]:
        raise WorkspaceUnavailableError("This workspace does not support pinned commands")

    def _journal_body(self, vm: GuestComputer, body: dict[str, Any]) -> dict[str, Any]:
        """The exact body the guest journals; a provider that attaches identity extends this."""
        return body

    def _journal_fingerprint(self, vm: GuestComputer, body: dict[str, Any]) -> str:
        wire = self._journal_body(vm, body)
        return hashlib.sha256(json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    async def pinned(self, request: dict[str, Any], fingerprint: str | None = None, *, dispatch: bool,
                     authorize: Callable[[bool], Awaitable[None]],
                     observe_for: float | None = None) -> dict[str, Any]:
        """Observe one durable command without ever resubmitting an uncertain attempt.

        ``observe_for`` shortens the wait for a settled journal; ``None`` keeps the
        request's own timeout as the bound.
        """
        await authorize(False)
        vm = await self._get()
        await authorize(False)
        await self._pinned_ready(vm)
        if fingerprint is None:
            fingerprint = self._journal_fingerprint(vm, request)
        limit = request.get("max_output_bytes", MAX_OUTPUT_BYTES)
        output = {"stdout": bytearray(), "stderr": bytearray()}
        async with vm.lock:
            if dispatch:
                await authorize(False)
                try:
                    await self._pinned_request(vm, "/command", request, authorize)
                except (ObservationError, httpx.TransportError):
                    pass  # The journal, not a second POST, owns the outcome.
            deadline = time.monotonic() + (request.get("timeout") or 900) + 30
            if observe_for is not None:
                deadline = min(deadline, time.monotonic() + observe_for)
            while True:
                await authorize(False)
                try:
                    result = await self._pinned_request(vm, "/command/read", {
                        "id": request["id"], **{name: len(value) for name, value in output.items()},
                    }, authorize)
                    if result.get("fingerprint") != fingerprint:
                        raise ObservationError("The command journal does not match the original request")
                    lengths = []
                    for name, value in output.items():
                        chunk = base64.b64decode(result[name], validate=True)
                        lengths.append(len(chunk))
                        value.extend(chunk)
                    if sum(map(len, output.values())) > limit:
                        raise ObservationError("The command journal exceeds the admitted output bound")
                    if result.get("state") == "done" and not any(length == 128 * 1024 for length in lengths):
                        if (type(result.get("exit_code")) is not int or type(result.get("timed_out")) is not bool
                                or type(result.get("output_limited")) is not bool
                                or result["timed_out"] and result["output_limited"]):
                            raise ObservationError("The command journal has no valid settlement")
                        text = {name: value.decode("utf-8", "replace") for name, value in output.items()}
                        if sum(len(value.encode()) for value in text.values()) > limit:
                            raise ObservationError("The command journal exceeds the admitted text bound")
                        return {"exit_code": result["exit_code"], "timed_out": result["timed_out"],
                                "output_limited": result["output_limited"],
                                **text}
                    if result.get("state") not in {"running", "done"}:
                        raise ObservationError("The command outcome is unknown")
                except (KeyError, ValueError, TypeError, httpx.TransportError) as error:
                    raise ObservationError("The command outcome cannot be observed") from error
                if time.monotonic() >= deadline:
                    raise ObservationError("The command outcome cannot be observed")
                await asyncio.sleep(.15)

    async def run(
        self, command: WorkspaceCommand, *, shell: bool = False,
        env: Mapping[str, str] | None = None, timeout: float | None = None,
    ) -> CommandResult:
        validate_timeout(timeout)
        if isinstance(command, str):
            if not shell:
                raise TypeError("String commands require shell=True")
            argv = ["/bin/sh", "-c", command]
        else:
            if shell:
                raise TypeError("Argument sequences require shell=False")
            argv = list(command)
        if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise ValueError("Command must be a nonempty string sequence without NUL")
        if env is not None and any(
            not isinstance(key, str) or not key or "=" in key or "\x00" in key
            or not isinstance(value, str) or "\x00" in value for key, value in env.items()
        ):
            raise ValueError("Invalid command environment")
        vm = await self._get()
        async with vm.lock:
            return await self._run_command(vm, argv, env, timeout)

    async def _run_command(
        self, vm: GuestComputer, argv: list[str], env, timeout, *,
        before_dispatch: Callable[[dict[str, Any], str], Awaitable[None]] | None = None,
        command_id: str | None = None,
    ) -> CommandResult:
        claim = _DISPATCH.get() if command_id is None else None
        if claim is not None:
            _DISPATCH.set(None)  # Only the launch command carries the call's identity.
            command_id, before_dispatch = claim.command_id, claim.before_dispatch
        request = {"id": command_id or uuid4().hex, "command": argv, "env": dict(env or {}), "timeout": timeout}
        identity = request["id"]
        output: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        if before_dispatch is not None:
            # The receipt must name the journal before the command can reach the guest.
            await before_dispatch(request, self._journal_fingerprint(vm, request))
        try:
            try:
                await vm.request(
                    "/command", self._journal_body(vm, request) if before_dispatch is not None else request,
                )
            except (ObservationError, httpx.TransportError):
                pass  # Resolve a lost ACK by observation, never resubmission.
            while True:
                try:
                    result = await vm.request("/command/read", {
                        "id": identity, **{key: len(value) for key, value in output.items()},
                    })
                except (ObservationError, httpx.TransportError):
                    if not await vm.alive():
                        raise WorkspaceUnavailableError("Guest workspace terminated") from None
                    raise
                for stream, value in output.items():
                    value.extend(base64.b64decode(result[stream], validate=True))
                text = {key: value.decode("utf-8", "replace") for key, value in output.items()}
                if sum(map(len, output.values())) > MAX_OUTPUT_BYTES:
                    raise WorkspaceOutputLimitError(
                        "Command output exceeds 32 MiB", limit=MAX_OUTPUT_BYTES, **text,
                    )
                if result["state"] == "done":
                    if any(len(base64.b64decode(result[key])) == 128 * 1024 for key in output):
                        continue
                    if result.get("timed_out"):
                        raise WorkspaceTimeoutError("Guest command timed out", **text)
                    return CommandResult(exit_code=result["exit_code"], **text)
                if result["state"] not in {"running"}:
                    raise ObservationError("Guest command outcome is unknown")
                await asyncio.sleep(.15)
        except BaseException:
            try:
                await asyncio.shield(vm.request("/command/stop", {"id": identity}))
            except (RuntimeError, httpx.TransportError, OSError):
                logger.warning("Could not confirm guest command cancellation")
            raise


class WorkspaceProviders(AbstractCapability[RunScope]):
    def __init__(self, settings: Settings, modal: AbstractCapability[RunScope], database: Any = None):
        from .runner_workspace import RunnerSandbox
        self.providers = {"runner": RunnerSandbox(settings, database)}
        self.settings = settings

    def get_workspace(
        self, ctx: RunContext[RunScope], *, ref: WorkspaceRef | None, invocation_id: str | None = None,
    ) -> WorkspaceBackend | None:
        provider = ref.provider if ref else "runner"
        if provider not in self.providers:
            raise WorkspaceUnavailableError("Unsupported workspace provider")
        target = self.providers[provider]
        if invocation_id is not None:
            return target.get_workspace(ctx, ref=ref, invocation_id=invocation_id)
        return target.get_workspace(ctx, ref=ref)
