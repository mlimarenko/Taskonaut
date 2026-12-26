"""Provider-validated observations and native persistence hooks, not write retries."""

from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

GoalEffect = Literal["read", "write", "publish", "deploy", "delete"]
Outcome = Literal["confirmed", "conflict", "unknown", "not_dispatched"]
Basis = Literal["current_state", "acknowledged_identity", "insufficient_evidence", "stale_before_image", "refused"]


class ConnectorObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_serialization_defaults_required=True)
    outcome: Outcome
    basis: Basis
    observed_at: str
    issuer: Literal["taskonaut.connector"] = "taskonaut.connector"
    atomic: Literal[False] = False
    attribution: Literal["not_proven"] = "not_proven"


class ConnectorLifecycle(Protocol):
    async def prepare(self, before: dict[str, Any] | None, desired: dict[str, Any]) -> None: ...
    async def acknowledge(self, value: dict[str, Any]) -> None: ...
    async def observe(self, outcome: Outcome, basis: Basis, value: dict[str, Any] | None) -> None: ...
