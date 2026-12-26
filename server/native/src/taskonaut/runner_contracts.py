"""Installation-configured identity for fixed shell and desktop workloads."""

import hashlib
import ipaddress
import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

RunnerMode = Literal["shell", "desktop"]
RunnerServiceMode = Literal["shell", "desktop", "unified"]
RunnerPublicState = Literal["assigned", "unassigned", "retained", "unavailable"]


def identity_digest(identity: RunnerIdentity) -> str:
    return hashlib.sha256(json.dumps(identity.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def endpoint_key(value: str) -> str:
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        pass  # Validated DNS hostname, rather than an IP literal.
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme.lower()}|{host}|{port}"


def read_control_token(path: str | Path) -> str:
    token = Path(path).read_text().strip()
    if not token or len(token) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError("Invalid runner control token")
    return token


class RunnerScope(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_serialization_defaults_required=True,
    )

    actor_id: str = Field(min_length=1, max_length=256)
    workspace_key: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("actor_id")
    @classmethod
    def exact_identifier(cls, value: str) -> str:
        if "\x00" in value or value != value.strip() or value == "*":
            raise ValueError("Runner scope identifiers must be nonempty exact identifiers")
        return value


class RunnerIdentity(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_serialization_defaults_required=True,
    )

    runner_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")
    scope: RunnerScope
    image: str = Field(pattern=r"^[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}$")
    source_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    storage_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    helpers_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    def require_scope(self, scope: RunnerScope) -> None:
        if self.scope != scope:
            raise PermissionError("Configured runner belongs to another execution scope")


class RunnerBinding(RunnerIdentity):
    shell_url: str
    desktop_url: str | None
    unified: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def workspace_id(self) -> str:
        return f"{self.runner_id}:{self.storage_id}"

    @field_validator("shell_url", "desktop_url")
    @classmethod
    def endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if (
            value != value.strip()
            or any(ord(character) < 33 or ord(character) == 127 for character in value)
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("Runner endpoint must be an explicit HTTP(S) origin without credentials")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            if (
                not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)
                or parsed.hostname.lower().rstrip(".") == "localhost"
                or parsed.hostname.lower().rstrip(".").endswith(".localhost")
            ):
                raise ValueError("Invalid runner endpoint hostname") from None
        else:
            if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
                raise ValueError("Runner endpoint cannot target loopback, link-local or multicast")
        if parsed.port is not None and not 0 < parsed.port < 65536:
            raise ValueError("Invalid runner endpoint port")
        return value.rstrip("/")

    @model_validator(mode="after")
    def separate_workloads(self) -> RunnerBinding:
        if not self.unified and self.desktop_url is not None and endpoint_key(self.shell_url) == endpoint_key(self.desktop_url):
            raise ValueError("Shell and desktop require separate configured endpoints")
        return self

    @property
    def identity(self) -> RunnerIdentity:
        return RunnerIdentity.model_validate(
            {name: getattr(self, name) for name in RunnerIdentity.model_fields}
        )


class PreparedDesktopSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    home_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    journal_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")

    @field_validator("url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        result = RunnerBinding.endpoint(value)
        assert result is not None
        return result


class PreparedRunnerSlot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    runner_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")
    image: str = Field(pattern=r"^[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}$")
    source_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    storage_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    helpers_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    shell_url: str
    projects_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    downloads_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    home_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    journal_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    desktop: PreparedDesktopSlot | None = None
    unified: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if self.desktop is None:
            value.pop("desktop", None)
        if not self.unified:
            value.pop("unified", None)
        return value

    @field_validator("shell_url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        result = RunnerBinding.endpoint(value)
        assert result is not None
        return result

    @model_validator(mode="after")
    def distinct_storage(self) -> PreparedRunnerSlot:
        ids = (self.storage_id, *self.component_ids())
        if len(set(ids)) != len(ids):
            raise ValueError("Runner storage identifiers must be distinct")
        if self.unified and self.desktop is not None:
            raise ValueError("Unified slots use a single endpoint and four storage roots")
        if self.desktop is not None and endpoint_key(self.shell_url) == endpoint_key(self.desktop.url):
            raise ValueError("Shell and desktop require separate configured endpoints")
        return self

    def supported_modes(self) -> tuple[RunnerMode, ...]:
        if self.unified or self.desktop is not None:
            return ("shell", "desktop")
        return ("shell",)

    def component_ids(self) -> tuple[str, ...]:
        ids = (self.projects_id, self.downloads_id, self.home_id, self.journal_id)
        return (*ids, self.desktop.home_id, self.desktop.journal_id) if self.desktop else ids

    def endpoint_for(self, mode: RunnerMode) -> str | None:
        if mode == "shell":
            return self.shell_url
        if mode == "desktop":
            if self.unified:
                return self.shell_url
            return self.desktop.url if self.desktop else None
        raise ValueError("Invalid runner mode")

    def identity_for(self, scope: RunnerScope) -> RunnerBinding:
        data = self.model_dump(exclude={"projects_id", "downloads_id", "home_id", "journal_id", "desktop"})
        if self.unified:
            return RunnerBinding.model_validate({
                **data, "scope": scope, "desktop_url": self.shell_url, "unified": True,
            })
        return RunnerBinding.model_validate({
            **data, "scope": scope, "desktop_url": self.desktop.url if self.desktop else None,
        })


class RunnerAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: PreparedRunnerSlot
    reservation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    identity: RunnerIdentity


class RunnerAssignmentUnassigned(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["unassigned"]
    mode: RunnerServiceMode
    protocol: Literal[2]


class RunnerDesktopStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: RunnerIdentity
    start_id: str = Field(min_length=1, max_length=256)


class RunnerDesktopObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["stopped", "starting", "ready", "uncertain"]
    start_id: str | None


def slot_digest(slot: PreparedRunnerSlot) -> str:
    return hashlib.sha256(json.dumps(
        slot.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode()).hexdigest()


class RunnerHealth(RunnerIdentity):
    mode: RunnerServiceMode
    status: Literal["ready"]
    protocol: Literal[1, 2] = 1

    def require_binding(self, binding: RunnerBinding, mode: RunnerMode) -> None:
        identity = RunnerIdentity.model_validate(self.model_dump(exclude={"mode", "status", "protocol"}))
        expected_mode: RunnerServiceMode = "unified" if getattr(binding, "unified", False) else mode
        if self.mode != expected_mode or identity != binding.identity:
            raise PermissionError("Runner identity, storage, image or mode does not match its binding")


RunnerAdmissionReason = Literal[
    "wrong_scope",
    "runner_unavailable",
    "capacity_exhausted",
    "unsupported_mode",
]


class RunnerAdmission(BaseModel):
    """Mechanical pre-inference result for one exact runner scope and modes."""

    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)

    required: bool
    admissible: bool
    reason: RunnerAdmissionReason | None = None
    detail: str = Field(default="", max_length=1000)
    modes: tuple[RunnerMode, ...] = ()
    identity: RunnerIdentity | None = None
