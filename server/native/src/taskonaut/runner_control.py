"""Transport to an explicitly bound prepared runner; writes are never retried."""
import asyncio
from typing import Any

import httpx
from pydantic_ai.workspaces import WorkspaceUnavailableError

from .runner_contracts import (
    PreparedRunnerSlot,
    RunnerAssignmentRequest,
    RunnerAssignmentUnassigned,
    RunnerBinding,
    RunnerDesktopObservation,
    RunnerDesktopStartRequest,
    RunnerHealth,
    RunnerMode,
    RunnerScope,
    identity_digest,
    read_control_token,
    slot_digest,
)


class ObservationError(RuntimeError):
    """The operation's outcome cannot be observed and must not be replayed."""


class UnknownCommand(ObservationError):
    """The runner journal holds no record of this command identity."""


class RunnerControl:
    def __init__(self, settings: Any, *, database: Any = None, session_id: str | None = None):
        self.settings = settings
        self.database, self.session_id = database, session_id

    async def get(self, identity: str, *, scope: RunnerScope, mode: RunnerMode = "shell") -> RunnerComputer:
        from .runner_capacity import RunnerCapacity

        if self.database is not None and self.session_id is not None:
            binding = await RunnerCapacity(self.database).resolve(self.session_id, scope, workspace_id=identity)
        else:
            binding = RunnerCapacity.configured(self.settings, scope, identity)
        binding.identity.require_scope(scope)
        computer = RunnerComputer(binding, mode, self.settings.runner_identity_token_file)
        try:
            read_control_token(self.settings.runner_identity_token_file)
        except (OSError, TypeError, ValueError) as exc:
            raise WorkspaceUnavailableError("Runner control authentication unavailable") from exc
        await computer.alive()
        return computer

    async def assignment(self, slot: PreparedRunnerSlot, reservation_id: str, binding: RunnerBinding, *,
                         mode: RunnerMode = "shell", observe: bool = False) -> bool:
        """Commit one reserved birth or observe it; neither operation runs a command."""
        if binding != slot.identity_for(binding.scope):
            raise PermissionError("The reserved identity does not match its prepared slot")
        endpoint = slot.endpoint_for(mode)
        if endpoint is None:
            raise WorkspaceUnavailableError("The prepared slot does not support the requested mode")
        try:
            headers = {
                "Authorization": f"Bearer {read_control_token(self.settings.runner_identity_token_file)}",
                "X-Taskonaut-Runner-Identity": slot_digest(slot),
            }
            body = RunnerAssignmentRequest(slot=slot, reservation_id=reservation_id, identity=binding.identity).model_dump()
            async with httpx.AsyncClient(follow_redirects=False, timeout=15, trust_env=False) as client:
                response = await client.post(endpoint + ("/assignment/read" if observe else "/assignment"),
                                             json=body, headers=headers)
                response.raise_for_status()
                value = response.json()
            expected_mode = "unified" if slot.unified else mode
            if observe and value == RunnerAssignmentUnassigned(status="unassigned", mode=expected_mode, protocol=2).model_dump():
                return False
            health = RunnerHealth.model_validate(value)
            health.require_binding(binding, mode)
            if health.protocol != 2:
                raise ValueError("Assignment requires protocol 2")
            return True
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            raise ObservationError("Prepared slot assignment could not be observed") from exc

    async def reset(self, slot: PreparedRunnerSlot, *, mode: RunnerMode = "shell") -> RunnerAssignmentUnassigned:
        """Reset a prepared slot back to unassigned; safe to retry because reset is idempotent."""
        endpoint = slot.endpoint_for(mode)
        if endpoint is None:
            raise WorkspaceUnavailableError("The prepared slot does not support the requested mode")
        try:
            headers = {
                "Authorization": f"Bearer {read_control_token(self.settings.runner_identity_token_file)}",
                "X-Taskonaut-Runner-Identity": slot_digest(slot),
            }
            timeout = httpx.Timeout(15, read=60)
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    endpoint + "/reset", json={"slot": slot.model_dump()}, headers=headers,
                )
                response.raise_for_status()
                result = RunnerAssignmentUnassigned.model_validate(response.json())
            expected_mode = "unified" if slot.unified else mode
            if result.status != "unassigned" or result.protocol != 2 or result.mode != expected_mode:
                raise ValueError("Runner reset did not confirm unassigned state")
            return result
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            raise ObservationError("Prepared slot reset could not be confirmed") from exc

    async def start_preview(
        self, binding: RunnerBinding, command: list[str], port: int,
        *, ttl_seconds: int = 600, mode: RunnerMode = "desktop",
    ) -> dict[str, Any]:
        computer = RunnerComputer(binding, mode, self.settings.runner_identity_token_file)
        return await computer._post(
            "/preview/start",
            {
                "identity": binding.identity.model_dump(),
                "mode": mode,
                "command": command,
                "port": port,
                "ttl_seconds": ttl_seconds,
            },
        )

    async def stop_preview(
        self, binding: RunnerBinding, preview_id: str | None = None,
        *, mode: RunnerMode = "desktop",
    ) -> dict[str, Any]:
        computer = RunnerComputer(binding, mode, self.settings.runner_identity_token_file)
        body: dict[str, Any] = {"identity": binding.identity.model_dump(), "mode": mode}
        if preview_id is not None:
            body["preview_id"] = preview_id
        return await computer._post("/preview/stop", body)

    async def desktop_observation(self, binding: RunnerBinding, start_id: str) -> RunnerDesktopObservation:
        request = RunnerDesktopStartRequest(identity=binding.identity, start_id=start_id)
        computer = RunnerComputer(binding, "desktop", self.settings.runner_identity_token_file)
        try:
            observation = RunnerDesktopObservation.model_validate(
                await computer._post("/desktop/read", request.model_dump(mode="json")),
            )
            if observation.start_id not in (None, start_id):
                raise ValueError("Desktop start identity mismatch")
            return observation
        except ValueError as exc:
            raise ObservationError("Desktop state could not be observed") from exc

    async def start_desktop(self, binding: RunnerBinding, start_id: str) -> RunnerDesktopObservation:
        request = RunnerDesktopStartRequest(identity=binding.identity, start_id=start_id)
        computer = RunnerComputer(binding, "desktop", self.settings.runner_identity_token_file)
        previous = await self.desktop_observation(binding, start_id)
        if previous.status != "stopped" or previous.start_id is not None:
            raise ObservationError("Desktop start was already attempted or cannot be safely started")
        try:
            result = await computer._post("/desktop/start", request.model_dump(mode="json"))
        except ObservationError:
            # An observation can identify the retained start but cannot make a
            # lost acknowledgement safe to replay as a desktop action.
            try:
                await self.desktop_observation(binding, start_id)
            except ObservationError:
                pass  # Both the start and its observation remain uncertain.
            raise
        try:
            observation = RunnerDesktopObservation.model_validate(result)
            if observation.start_id != start_id or observation.status != "ready":
                raise ValueError("Desktop start has not been confirmed")
            return observation
        except ValueError as exc:
            raise ObservationError("Desktop start outcome is uncertain") from exc


class RunnerComputer:
    def __init__(self, binding: RunnerBinding, mode: RunnerMode, token_file):
        if mode not in ("shell", "desktop"):
            raise ValueError("Invalid runner mode")
        self.binding = binding
        self.mode: RunnerMode = mode
        url = binding.shell_url if mode == "shell" else binding.desktop_url
        if url is None:
            raise WorkspaceUnavailableError("This prepared environment has no desktop capability")
        self.url = url
        self.lock = asyncio.Lock()
        self.token_file = token_file

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {read_control_token(self.token_file)}", "X-Taskonaut-Runner-Identity": identity_digest(self.binding.identity)}

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            # Desktop startup waits for both profile initialization (30s) and
            # READY (90s), plus durable receipt writes. Other calls stay short.
            timeout = httpx.Timeout(15, read=150 if path == "/desktop/start" else 15)
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, trust_env=False) as client:
                response = await client.post(self.url + path, json=body, headers=self.auth_headers)
                if response.status_code == 404:
                    raise UnknownCommand("The runner journal has no record of the command")
                response.raise_for_status()
                value = response.json()
                if not isinstance(value, dict):
                    raise TypeError("Invalid runner response")
                return value
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            raise ObservationError("Runner operation could not be observed") from exc

    async def alive(self) -> bool:
        value = await self._post("/health", {})
        try:
            RunnerHealth.model_validate(value).require_binding(self.binding, self.mode)
        except ValueError as exc:
            raise ObservationError("Invalid runner health response") from exc
        return True

    async def request(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path not in {"/command", "/command/read", "/command/stop"}:
            raise ValueError("Unsupported runner operation")
        await self.alive()
        return await self._post(path, {**body, "identity": self.binding.identity.model_dump(), "mode": self.mode})
